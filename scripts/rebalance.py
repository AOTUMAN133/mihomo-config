#!/usr/bin/env python3
"""每日重组: 按每个「服务自动组」的真实测速目标, 从候选节点里选出最快的 Top N,
写回该组的 filter 正则, 再热重载 mihomo。

流程:
  1. 所有测速都走 mihomo 的 /group/<候选池组>/delay?url=<目标> 接口(内核自己并发测),
     候选池组默认用「♻️ 自动选择」(含全部 provider 节点, 不带 Top10 过滤);
  2. 对每个以 " 自动" 结尾的 url-test 组: 用它自己的 url 测一遍 -> 按延迟升序取前 N;
  3. 把这 N 个节点名写成该组的 filter (^(?:n1|n2|...)$) 并写回配置文件(原地写, 保留属主/权限);
  4. PUT /configs?force=true 热重载。

因为候选池是「自动选择」组而不是该组自己, 所以昨天已经把 filter 缩到 10 个,
今天仍然能在全部节点里重选 (不会越缩越小)。

用法:
  python3 scripts/rebalance.py --config /path/config.yaml [--api http://127.0.0.1:9090] [--secret xxx]
  python3 scripts/rebalance.py --dry-run
  python3 scripts/rebalance.py --only YouTube --dry-run
  --secret 不传时自动读 config.yaml 顶层的 secret 字段。

依赖: pyyaml
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import yaml

DEFAULT_API = "http://127.0.0.1:9090"
DEFAULT_POOL = "🚀 手动选择"
DEFAULT_TIMEOUT = 5000


def _open(url, data=None, method="GET", secret="", timeout=60):
    headers = {}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    if data is not None:
        headers["Content-Type"] = "application/json"
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout)


def api(api_base, path, data=None, method="GET", secret="", timeout=60):
    try:
        with _open(api_base.rstrip("/") + path, data, method, secret, timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:
        return 0, str(e)


def pick_pool(api_base, secret, pool_name):
    """测速池必须是 Selector 组: 只有 Selector 走 GroupBase.URLTest 才会用我们传的 url。
    URLTest 组的 /group/{name}/delay?url= 会被 mihomo 忽略(固定用组自己的 url)。"""
    st, d = api(api_base, "/proxies", secret=secret)
    if st != 200 or not d:
        raise SystemExit("取不到 /proxies (controller 地址/secret 对吗? mihomo 在跑吗?)")
    proxies = d.get("proxies") or {}
    g = proxies.get(pool_name)
    if g and g.get("type") == "Selector" and g.get("all"):
        return pool_name, len(g["all"])
    best = None
    for nm, p in proxies.items():
        if p.get("type") == "Selector":
            n = len(p.get("all") or [])
            if best is None or n > best[1]:
                best = (nm, n)
    if not best:
        raise SystemExit("找不到 Selector 类型的候选池组 (需要 select 组才能按 url 真测速)")
    return best


def group_names(api_base, secret):
    """所有不是真实节点的名字(策略组 + 内置) — 从 group delay 结果里剔除"""
    st, d = api(api_base, "/proxies", secret=secret)
    if st != 200 or not d:
        return set()
    return set((d.get("proxies") or {}).keys())


def group_delay(api_base, secret, group, url, timeout=DEFAULT_TIMEOUT):
    q = urllib.parse.urlencode({"url": url, "timeout": timeout})
    p = "/group/" + urllib.parse.quote(group, safe="") + "/delay?" + q
    st, d = api(api_base, p, secret=secret, timeout=timeout / 1000 + 30)
    if st != 200 or not isinstance(d, dict):
        return None
    return d


def _name_from_line(line):
    """从 '  - name: "..."' / '- name: ...' 里取 name 值(yaml 解析, 支持引号/转义/注释)"""
    m = re.match(r"^\s*-\s+name:\s*(.+?)\s*$", line)
    if not m:
        return None
    try:
        return yaml.safe_load("k: " + m.group(1))["k"]
    except Exception:
        return None


def find_block(lines, name):
    """返回 (start, end) 一个 proxy-group 块的行区间 (支持任意缩进/带引号 name)"""
    n = len(lines)
    for i, l in enumerate(lines):
        if _name_from_line(l.strip()) == name and l.lstrip().startswith("- name:" if False else "- "):
            ind = len(l) - len(l.lstrip(" "))
            e = i + 1
            while e < n:
                ln = lines[e]
                if not ln.strip():
                    e += 1
                    continue
                li = len(ln) - len(ln.lstrip(" "))
                if li <= ind and ln.lstrip()[:1] != "-":
                    break
                if li <= ind and ln.lstrip().startswith("- "):
                    break
                e += 1
            return i, e
    return None


def set_filter(lines, name, regex):
    blk = find_block(lines, name)
    if not blk:
        return False
    s, e = blk
    val = json.dumps(regex, ensure_ascii=False)
    # 找字段缩进 (type: 那一行的缩进)
    f_ind = None
    for i in range(s + 1, e):
        if lines[i].strip().startswith("type:"):
            f_ind = len(lines[i]) - len(lines[i].lstrip(" "))
            break
    if f_ind is None:
        f_ind = (len(lines[s]) - len(lines[s].lstrip(" "))) + 2
    pad = " " * f_ind
    for i in range(s, e):
        if lines[i].strip().startswith("filter:"):
            lines[i] = pad + "filter: " + val + "\n"
            return True
    for i in range(s, e):
        if lines[i].strip() in ("use:", "proxies:"):
            lines.insert(i, pad + "filter: " + val + "\n")
            return True
    lines.insert(e, pad + "filter: " + val + "\n")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="dist/config.yaml", help="要重组的配置文件")
    ap.add_argument("--api", default=os.environ.get("MIHOMO_API", DEFAULT_API))
    ap.add_argument("--secret", default=os.environ.get("MIHOMO_SECRET", ""))
    ap.add_argument("--pool", default=DEFAULT_POOL)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="只处理名字含该子串的组(调试)")
    a = ap.parse_args()

    cfg_path = os.path.abspath(a.config)
    if not os.path.isfile(cfg_path):
        sys.exit("找不到配置: " + cfg_path)
    text = open(cfg_path, encoding="utf-8").read()
    cfg = yaml.safe_load(text)
    if not a.secret:
        a.secret = str(cfg.get("secret") or "")
    groups = [g for g in (cfg.get("proxy-groups") or []) if g.get("type") == "url-test"
              and str(g.get("name", "")).endswith(" 自动")]
    if a.only:
        groups = [g for g in groups if a.only in str(g.get("name", ""))]
    if not groups:
        sys.exit("没找到以 ' 自动' 结尾的 url-test 组")

    pool, pool_size = pick_pool(a.api, a.secret, a.pool)
    print(f"[rebalance] 候选池: {pool} ({pool_size} 节点), 待重组组: {len(groups)}, api={a.api}", flush=True)
    gnames = group_names(a.api, a.secret)   # 组/内置的名字，从测速结果里剔除（只留真实节点）

    lines = text.splitlines(keepends=True)
    summary, failed = [], []
    t0 = time.time()
    for g in groups:
        name, url = g["name"], g.get("url")
        if not url:
            continue
        t1 = time.time()
        d = group_delay(a.api, a.secret, pool, url, a.timeout)
        if d is None:
            print(f"[rebalance] {name}: 测速接口失败, 跳过", flush=True)
            failed.append(name)
            continue
        d = {k: v for k, v in d.items() if k not in gnames}
        deltas = sorted((v, n) for n, v in d.items() if isinstance(v, (int, float)) and v > 0)
        top = [n for _, n in deltas[:a.top]]
        if not top:
            print(f"[rebalance] {name}: 无可测节点, 保持原 filter", flush=True)
            failed.append(name)
            continue
        summary.append((name, url, deltas[0][0], len(top), deltas[:3]))
        print(f"[rebalance] {name}: {len(d)} 可测 -> top{len(top)}, 最快 {deltas[0][0]}ms, 用时 {time.time()-t1:.1f}s", flush=True)
        if not a.dry_run:
            regex = "^(?:" + "|".join(re.escape(n) for n in top) + ")$"
            if not set_filter(lines, name, regex):
                print(f"[rebalance] !! 在配置文件里找不到组块: {name}")
                failed.append(name)

    if not a.dry_run and summary:
        new_text = "".join(lines)
        yaml.safe_load(new_text)  # 语法自检
        # 原地写(同一 inode): 保留原属主/权限
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(new_text)
        st, _ = api(a.api, "/configs?force=true", data={"path": cfg_path}, method="PUT", secret=a.secret, timeout=120)
        print(f"[rebalance] 已写回 {cfg_path} 并热重载 (HTTP {st})", flush=True)

    if a.dry_run:
        for name, url, best, k, top3 in summary:
            print(f"  {name}: top{k}, 最快 {best}ms -> " + ", ".join(f"{n}({d})" for d, n in top3))
    print(f"[rebalance] 完成: 成功 {len(summary)}, 跳过/失败 {len(failed)}, 用时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
