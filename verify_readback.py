#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chunk_run 通道写后独立逐格校验（方案一·回读瘦身配套，2026-12-21 固化）。

与 verify.py post 的分工：verify.py post 是旧 agent_run 通道（数组 payload、
结构化读）；本脚本对应 chunk_run assemble 产出的对象 payload（{values, changed_values}），
吃写后【一次全量】CSV 回读，逐格比对 A/B 并核验 PING 完好。

口径（runbook 24.2/24.3）：
- 写后只发一次 get_cell_data(start_row=0,end_row=20000,return_csv=true) 全量回读，
  PING 由本脚本在全量 CSV 里定位核验，不再分段探测补读。
- A 列逐格未改（SHA 前后一致，BAD/MISS/EXTRA=0）；B 与 payload values 逐格一致
  （B_BAD/B_MISS=0）；PING 行 A 空 / B=PING 完好。

用法：
  python3 verify_readback.py --input input.csv --payload /tmp/qa_run/payload.json \
      --readback /tmp/qa_run/readback.csv
退出码：0=PASS；2=存在不一致，禁止报成功。
"""
import argparse, csv, hashlib, json, sys


def rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.reader(f))


def norm(s):
    return (s or "").strip().strip("'\"").strip()


def cell(rs, r, c):
    if r < 0 or r >= len(rs):
        return None
    x = rs[r]
    return x[c] if c < len(x) else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="写前 input.csv（A 列基准 + 期望 PING 行）")
    ap.add_argument("--payload", required=True, help="assemble 产出的 payload.json")
    ap.add_argument("--readback", required=True, help="写后全量回读 CSV（0-20000 一次读）")
    a = ap.parse_args()

    before, rb = rows(a.input), rows(a.readback)
    pl = json.load(open(a.payload, encoding="utf-8"))
    vals = pl["values"] if isinstance(pl, dict) else pl

    # A 列映射（row0 -> 串号），跳表头
    a0 = {r: norm(x[0]) for r, x in enumerate(before) if r != 0 and x and norm(x[0])}
    a1 = {r: norm(x[0]) for r, x in enumerate(rb) if r != 0 and x and norm(x[0])}
    sha0 = hashlib.sha256("\n".join(a0.values()).encode()).hexdigest()[:16]
    sha1 = hashlib.sha256("\n".join(a1.values()).encode()).hexdigest()[:16]
    a_bad = [r for r in a0 if a1.get(r) != a0[r]]
    a_miss = [r for r in a0 if r not in a1]
    a_extra = [r for r in a1 if r not in a0]

    # B 列逐格比对 payload values
    b_bad, b_miss, n = [], [], 0
    for v in vals:
        r = int(v["row"])
        exp = v.get("string_value", "")
        got = cell(rb, r, 1)
        if got is None:
            b_miss.append(r)
            continue
        n += 1
        if norm(got) != norm(exp):
            b_bad.append((r, exp, got))

    # PING：写前基准里记录的 PING 行，写后必须仍 A 空 / B=PING；
    # 同时扫回读全量，任何 B=PING 行的 A 都必须为空。
    ping_expected = [r for r, x in enumerate(before)
                     if r != 0 and len(x) > 1 and norm(x[1]).upper() == "PING"]
    ping_bad = []
    for r in ping_expected:
        if norm(cell(rb, r, 0) or "") != "" or norm(cell(rb, r, 1) or "").upper() != "PING":
            ping_bad.append(r)
    for r, x in enumerate(rb):
        if r == 0:
            continue
        b1 = norm(x[1]) if len(x) > 1 else ""
        if b1.upper() == "PING" and norm(x[0]):
            ping_bad.append(r)

    print("A SHA %s->%s A_BAD=%d A_MISS=%d A_EXTRA=%d"
          % (sha0, sha1, len(a_bad), len(a_miss), len(a_extra)))
    print("B 比对 %d 格 B_BAD=%d B_MISS=%d" % (n, len(b_bad), len(b_miss)))
    print("PING 基准行:", ping_expected, "| 异常行:", ping_bad)
    for r, e, g in b_bad[:10]:
        print("  B不一致 row=%d 期望=%r 实际=%r" % (r, e, g))
    for r in a_bad[:10]:
        print("  A不一致 row=%d" % r)

    ok = not (a_bad or a_miss or a_extra or b_bad or b_miss or ping_bad)
    print("VERDICT:", "PASS 全部一致" if ok else "FAIL 存在不一致，禁止报成功")
    sys.exit(0 if ok else 2)


if __name__ == "__main__":
    main()
