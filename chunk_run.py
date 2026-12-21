#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查激活 · 分块断点续查器（环境回收长进程后的韧性方案）。

为什么需要：云主机环境会周期性回收长驻进程（实测 detached 守护查询在约 11 分钟、
平台 9222 重启瞬间被整体清理，且无 traceback、output 未写）。单进程跑完全量会在
中途被杀、前功尽弃。本器把全量拆成小块，每块在一个短前台进程内复用
check_activation.main() 的【全部已验证逻辑】（批量查询/分类/安全闸门/文案/映射），
块成功后把该行结果增量追加到 ckpt JSONL（fsync）；被杀只丢当前块，重跑自动跳过已完成行。

零业务分叉：不重写任何判定，只 monkeypatch 四个模块全局：
  C.read_doc      -> 仅当前块的 (row0,sn,old)
  C.write_back    -> 捕获 C.main 算出的 values（不真写表）
  C.launch_browser-> agent_run.patched_launch_browser（专用 profile，复用/拉起）
  C.wait_login    -> 非交互登录补全（is_logged_in/reload/SSO/gateway），失败抛 NEED_LOGIN

用法：
  python3 chunk_run.py chunk [--chunk 400] [--ckpt ckpt.jsonl] [--input input.csv]
  python3 chunk_run.py assemble [--ckpt ...] [--input input.csv] [--out output.json]
退出码：0=本块成功（或全部完成）；3=需要扫码登录(NEED_LOGIN)；2=安全闸门/异常中止（本块未存档）
"""
import sys
sys.dont_write_bytecode = True

import argparse
import json
import os
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_activation as C  # noqa: E402
import agent_run as A  # noqa: E402  导入即设置 C.PORT


def load_items(input_path):
    with open(input_path, encoding="utf-8") as f:
        return A.parse_csv(f.read())


def load_ckpt(path):
    done = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    done[int(d["row"])] = d["value"]
                except Exception:
                    pass
    return done


def append_ckpt(path, values):
    with open(path, "a", encoding="utf-8") as f:
        for v in values:
            f.write(json.dumps({"row": v["row"], "value": v["string_value"]},
                               ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def build_index(items):
    """返回 uniq(保序) 与 sn->[row0...]。"""
    uniq, sn_rows = [], {}
    for r0, sn, _b in items:
        if not sn:
            continue
        if sn not in sn_rows:
            sn_rows[sn] = []
            uniq.append(sn)
        sn_rows[sn].append(r0)
    return uniq, sn_rows


def select_chunk(items, uniq, sn_rows, done, chunk_size):
    """选下一批【整串号】未完成的 unique SN（同一 SN 的重复行一起进块），返回 chunk_items。"""
    def sn_done(sn):
        return all(r in done for r in sn_rows[sn])

    picked = []
    for sn in uniq:
        if sn_done(sn):
            continue
        picked.append(sn)
        if len(picked) >= chunk_size:
            break
    if not picked:
        return []
    picked_set = set(picked)
    rows = sorted(r0 for r0, sn, _b in items if sn in picked_set)
    old_by_row = {r0: b for r0, _s, b in items}
    return [(r0, next(s for rr, s, _ in items if rr == r0), old_by_row[r0]) for r0 in rows]


def make_settle(gate_sns):
    def settle(tab):
        # 复刻 agent_run.ensure_logged_in 的第 1/2 步（非交互），不进扫码等待循环
        ok, _ = C.is_logged_in(tab)
        if not ok:
            tab = C.reload_and_recheck(tab)   # 注意：返回单个 Tab，不是元组
            ok, _ = C.is_logged_in(tab)
        if not ok:
            A._sso_click(tab)
            time.sleep(6)
            tab = C.ensure_page(tab, force=True)
            C.wait_page_ready(tab)
            ok, _ = C.is_logged_in(tab)
        if ok and not C.gateway_ready(tab, gate_sns, tries=3):
            A._sso_click(tab)
            time.sleep(6)
            tab = C.ensure_page(tab, force=True)
            C.wait_page_ready(tab)
            ok = C.gateway_ready(tab, gate_sns, tries=3)
        if not ok:
            raise SystemExit("NEED_LOGIN")
        return tab
    return settle


def cmd_chunk(a):
    items = load_items(a.input)
    uniq, sn_rows = build_index(items)
    done = load_ckpt(a.ckpt)
    total_uniq = len(uniq)
    done_uniq = sum(1 for sn in uniq if all(r in done for r in sn_rows[sn]))

    chunk_items = select_chunk(items, uniq, sn_rows, done, a.chunk)
    if not chunk_items:
        print("ALL_DONE 已完成 %d/%d 去重串号（存档行 %d）" %
              (done_uniq, total_uniq, len(done)))
        return 0

    chunk_sns = []
    seen = set()
    for _r, sn, _b in chunk_items:
        if sn not in seen:
            seen.add(sn)
            chunk_sns.append(sn)
    gate_sns = uniq[:8] or chunk_sns[:8]

    print("CHUNK_START 本块 %d 行 / %d 去重串号；累计已完成 %d/%d；并发 C=%s" %
          (len(chunk_items), len(chunk_sns), done_uniq, total_uniq, C.BATCH_QUERY),
          flush=True)

    captured = []
    C.read_doc = lambda: chunk_items  # noqa: E731
    C.write_back = lambda values: captured.extend(list(values))  # noqa: E731
    C.launch_browser = A.patched_launch_browser
    C.wait_login = make_settle(gate_sns)

    t0 = time.time()
    try:
        C.main()
    except SystemExit as e:
        msg = str(e) or "aborted"
        if "NEED_LOGIN" in msg:
            print("NEED_LOGIN 登录态失效/未建立，需要重新扫码（本块未存档，重跑即可）", flush=True)
            return 3
        print("CHUNK_ABORT 安全闸门/中止：%s（本块未存档，重跑或降并发）" % msg, flush=True)
        return 2
    except Exception as e:  # noqa: BLE001
        print("CHUNK_EXC %r" % e, flush=True)
        print(traceback.format_exc()[-1200:], flush=True)
        return 2

    if not captured:
        print("CHUNK_EMPTY C.main 未产出 values（异常？），本块未存档", flush=True)
        return 2

    append_ckpt(a.ckpt, captured)
    for v in captured:
        done[int(v["row"])] = v["string_value"]
    done_uniq = sum(1 for sn in uniq if all(r in done for r in sn_rows[sn]))
    print("CHUNK_OK 本块存档 %d 行，用时 %.1fs；累计去重 %d/%d（存档行 %d）" %
          (len(captured), time.time() - t0, done_uniq, total_uniq, len(done)), flush=True)
    return 0


def is_ping_marker(text):
    """PING 标记行：A 空、B 列保留 PING，是流程故意放置的存活标记，绝不能清空或覆盖。"""
    return (text or "").strip().upper() == "PING"


def cmd_assemble(a):
    items = load_items(a.input)
    done = load_ckpt(a.ckpt)
    old_by_row = {r0: b for r0, _s, b in items}
    sn_by_row = {r0: s for r0, s, _b in items}

    values, missing = [], []
    ping_skipped, cleared_rows = [], []
    for r0, sn, old in items:
        if not sn:
            # A 空行分两类：
            #  ① PING 标记行：原样保留，不产出任何写入项（源头保护，不依赖下游过滤）；
            #  ② 其余 A 空但 B 有旧业务值的行：产出空串清空项（缩量批次清残留用）。
            if is_ping_marker(old):
                ping_skipped.append(r0)
                continue
            if old:
                cleared_rows.append(r0)
                values.append({"row": r0, "col": 1, "value_type": "STRING",
                               "string_value": ""})
            continue
        if r0 not in done:
            missing.append(r0)
            continue
        values.append({"row": r0, "col": 1, "value_type": "STRING",
                       "string_value": done[r0]})

    if missing:
        print("ASSEMBLE_INCOMPLETE 缺 %d 行未存档，例如 row=%s；请继续 chunk 后再 assemble"
              % (len(missing), missing[:10]))
        return 2

    changed, preview = [], []
    for v in values:
        r = v["row"]
        new = v["string_value"]
        old = old_by_row.get(r, "")
        if new != old:
            changed.append(v)
            preview.append({"screen_row": r + 1, "sn": sn_by_row.get(r, ""),
                            "old": old, "new": new})

    from collections import Counter
    def cat(t):
        if "查无此机" in t:
            return "查无此机"
        if "未激活" in t:
            return "未激活"
        if "待核" in t:
            return "待核"
        return "已激活"
    # 统计只计非空业务值：空串是“清空指令”，不是一种业务分类，不能计入已激活。
    stat = Counter(cat(v["string_value"]) for v in values if v["string_value"])

    result = {
        "ok": True,
        "platform": "Linux-chunked",
        "items": len(items),
        "missing_text": C.MISSING_TEXT,
        "elapsed_sec": None,
        "n_values": len(values),
        "changed_count": len(changed),
        "changed_values": changed,
        "preview": preview,
        "values": values,
        "stat": dict(stat),
        "ping_skipped_rows": ping_skipped,
        "cleared_rows": cleared_rows,
        "ckpt": a.ckpt,
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("ASSEMBLE_OK values=%d changed=%d 分类=%s" %
          (len(values), len(changed), dict(stat)))
    if ping_skipped:
        print("PING 标记行已保护、不写入：row0=%s（表行 %s）" %
              (ping_skipped, [r + 1 for r in ping_skipped]))
    if cleared_rows:
        print("A空B旧值清空项 %d 行（注意：gen_compact 默认丢弃空值，缩量清空需单独处理）：%s"
              % (len(cleared_rows), cleared_rows[:10]))
    print("已写 %s（verify.py pre 直接读 changed_values）" % a.out)
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("chunk")
    pc.add_argument("--input", default=os.path.join(HERE, "input.csv"))
    pc.add_argument("--ckpt", default=os.path.join(HERE, "ckpt.jsonl"))
    pc.add_argument("--chunk", type=int, default=400)
    pc.set_defaults(func=cmd_chunk)

    pa = sub.add_parser("assemble")
    pa.add_argument("--input", default=os.path.join(HERE, "input.csv"))
    pa.add_argument("--ckpt", default=os.path.join(HERE, "ckpt.jsonl"))
    pa.add_argument("--out", default=os.path.join(HERE, "output.json"))
    pa.set_defaults(func=cmd_assemble)

    a = ap.parse_args()
    sys.exit(a.func(a))


if __name__ == "__main__":
    main()
