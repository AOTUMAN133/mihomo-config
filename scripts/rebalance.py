#!/usr/bin/env python3
"""每日重组: 按每个「服务自动组」的真实测速目标, 从候选节点里选出最快的 Top N,
写回该组的 filter 正则, 再热重载 mihomo。

流程:
  1. 所有测速都走 mihomo 的 /group/<候选池组>/delay?url=<目标> 接口(它自己并发测),
     候选池组默认用「♻️ 自动选择」(含全部 provider 节点, 不带 Top10 过滤);
  2. 对每个以 " 自动" 结尾的 url-test 组: 用它自己的 url 测一遍 -> 按延迟升序取前 N;
  3. 把这 N 个节点名写成该组的 filter (^(?:n1|n2|...)$) 并写回配置文件;
  4. PUT /configs?force=true 热重载。

因为候选池是「自动选择」组而不是该组自己, 所以即使昨天已经把 filter 缩到 10 个,
今天仍然能在全部节点里重选 (不会越缩越小)。

用法:
  python3 scripts/rebalance.py                       # dist/config.yaml + http://127.0.0.1:9090
  python3 scripts/rebalance.py --config dist/config.yaml --api http://127.0.0.1:9090 --secret xxx --top 10
  python3 scripts/rebalance.py --dry-run             # 只打印, 不改文件不重载
  python3 scripts/rebalance.py --only YouTube --dry-run
  crontab 每天一次:  0 4 * * * cd /path/mihomo-config && python3 scripts/rebalance.py >> rebalance.log 2>&1

依赖: pyyaml (和 render.py 同款)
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

try:
    import yaml
except ImportError:
    sys.exit("需要 pyyaml:  pip install pyyaml")

DEFAULT_API = "http://127.0.0.1:9090"
DEFAULT_POOL = "♻️ 自动选择"
DEFAULT_TIMEOUT = 5000


def _open(url, data=None, method="GET", secret="", timeout=60):
    headers = {}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    if data is not None:
        headers["Content-Type"] = "application/json"
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    # 不走环境代理(很多机器上 http_proxy 指到别处, 会把 127.0.0.1 的 API 请求也带偏)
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
    """候选池组: 优先用指定的「♻️ 自动选择」, 否则取 all 最多的 url-test 组"""
    st, d = api(api_base, "/proxies", secret=secret)
    if st != 200 or not d:
        raise SystemExit("取不到 /proxies (controller 地址/secret 对吗? mihomo 在跑吗?)")
    proxies = d.get("proxies") or {}
    g = proxies.get(pool_name)
    if g and g.get("all"):
        return pool_name, len(g["all"])
    best = None
    for nm, p in proxies.items():
        if p.get("type") == "URLTest" and not nm.endswith(" 自动"):
            n = len(p.get("all") or [])
            if best is None or n > best[1]:
                best = (nm, n)
    if not best:
        raise SystemExit("找不到可用的候选池 url-test 组 (检查配置里有没有 ♻️ 自动选择)")
    return best


def group_delay(api_base, secret, group, url, timeout=DEFAULT_TIMEOUT):
    """让 mihomo 用它内部并发, 把这个组的所有成员按 url 测一遍 -> {node: delay}"""
    q = urllib.parse.urlencode({"url": url, "timeout": timeout})
    p = "/group/" + urllib.parse.quote(group, safe="") + "/delay?" + q
    st, d = api(api_base, p, secret=secret, timeout=timeout / 1000 + 30)
    if st != 200 or not isinstance(d, dict):
        return None
    return d


def find_block(lines, name):
    for i, l in enumerate(lines):
        if l.rstrip("\n") == "- name: " + name:
            e = i + 1
            while e < len(lines) and not lines[e].startswith("- ") and not lines[e].startswith("rules:"):
                e += 1
            return i, e
    return None


def set_filter(lines, name, regex):
    blk = find_block(lines, name)
    if not blk:
        return False
    s, e = blk
    val = json.dumps(regex, ensure_ascii=False)
    for i in range(s, e):
        if lines[i].strip().startswith("filter:"):
            lines[i] = "  filter: " + val + "\n"
            return True
    for i in range(s, e):
        if lines[i].strip() == "use:" or lines[i].strip() == "proxies:":
            lines.insert(i, "  filter: " + val + "\n")
            return True
    lines.insert(e, "  filter: " + val + "\n")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="dist/config.yaml", help="要重组的配置文件(默认 dist/config.yaml)")
    ap.add_argument("--api", default=os.environ.get("MIHOMO_API", DEFAULT_API))
    ap.add_argument("--secret", default=os.environ.get("MIHOMO_SECRET", ""))
    ap.add_argument("--pool", default=DEFAULT_POOL, help="候选池组名(默认 ♻️ 自动选择)")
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
        sys.exit("没找到以 ' 自动' 结尾的 url-test 组 (先重跑 render.py)")

    pool, pool_size = pick_pool(a.api, a.secret, a.pool)
    print(f"[rebalance] 候选池: {pool} ({pool_size} 节点), 待重组组: {len(groups)}, api={a.api}", flush=True)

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
            set_filter(lines, name, regex)

    if not a.dry_run and summary:
        new_text = "".join(lines)
        yaml.safe_load(new_text)  # 语法自检
        tmp = cfg_path + ".rebalance.tmp"
        open(tmp, "w", encoding="utf-8").write(new_text)
        os.replace(tmp, cfg_path)
        st, err = api(a.api, "/configs?force=true", data={"path": cfg_path}, method="PUT", secret=a.secret, timeout=120)
        print(f"[rebalance] 已写回 {cfg_path} 并热重载 (HTTP {st})", flush=True)

    if a.dry_run:
        for name, url, best, k, top3 in summary:
            print(f"  {name}: top{k}, 最快 {best}ms -> " + ", ".join(f"{n}({d})" for d, n in top3))
    print(f"[rebalance] 完成: 成功 {len(summary)}, 跳过/失败 {len(failed)}, 用时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
