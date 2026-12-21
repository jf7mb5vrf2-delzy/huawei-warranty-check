#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""方案二预研 · V20 按需请求 100 条小样 A/B 对照（只读，不写生产表）。

背景：现 query_batch 对全部串号都发第二轮 V20（getDeviceRightV20），未激活设备的
V20 结果对 B 值无贡献。本脚本在小样上同时采 RECORD 原始响应与【基准全量 V20】原始响应，
再在本地重放几条候选"按需 V20"策略，与基准逐串比对：
  - status 一致性（ACT 激活 / INACT 未激活 / NF 查无 / PEND 待核）
  - 致命误判：基准 ACT 被策略判成 INACT/NF（不可接受）
  - 保修日丢失：基准 ACT 有截止日，策略 ACT 但 end 留空（缺 V20 取日）
  - V20 请求省量：策略可跳过 V20 的串号占比

上生产前置条件：某策略 致命误判=0、status 一致率=100%，才允许纳入生产；
card=null 的耳机/平板类全靠 V20 兜底确认激活，任何策略都不可把这类跳过。

本脚本【不调用任何写表通道】，结果落临时目录，预研未上线，勿并入定时任务。

用法：
  离线自检（不启浏览器）：python3 ab_v20_compare.py --selftest
  真机小样对照：        python3 ab_v20_compare.py --input input.csv --limit 100 --out /tmp/qa_ab
"""
import sys
sys.dont_write_bytecode = True

import argparse
import csv
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_activation as C  # noqa: E402
import agent_run as A  # noqa: E402  导入即设置 C.PORT（VM 默认 9334）

CODE_NOT_FOUND = C.CODE_NOT_FOUND
HARD_CODES = C.HARD_CODES


def classify(rec, v20):
    """与 check_activation.query_batch 完全同口径的判定。
    返回 {status, end, card, code, v20_code, v20_act, name}。"""
    rec = rec or {}
    code = str(rec.get("responseCode") or "")
    dev = ((rec.get("responseData") or {}).get("deviceRecord") or {})
    card = (dev.get("electronicCardDate") or "").strip()
    name = dev.get("offeringName", "") or ""
    end, v20_act = C.right_card(v20)
    v20_code = str((v20 or {}).get("responseCode") or "")

    if code in HARD_CODES:
        return {"status": "PEND", "end": "", "card": card, "code": code,
                "v20_code": v20_code, "v20_act": v20_act, "name": name}

    activated = bool(card) or v20_act
    notfound = code == CODE_NOT_FOUND and not end and not v20_act
    if notfound:
        status = "NF"
    elif activated:
        status = "ACT"
    else:
        status = "INACT"
    return {"status": status, "end": end if status == "ACT" else "",
            "card": card, "code": code, "v20_code": v20_code,
            "v20_act": v20_act, "name": name}


# ---------------------------------------------------------------- 候选策略
# 每条策略返回 (status, end, used_v20)；used_v20=False 表示该策略跳过了 V20。

def decide_baseline(rec, v20, base):
    # P0 基准：全量 V20（现状）
    return base["status"], base["end"], True


def decide_skip5000(rec, v20, base):
    # P1：RECORD 已明确 5000 查无，不再发 V20
    if base["code"] == CODE_NOT_FOUND:
        return "NF", "", False
    return base["status"], base["end"], True


def decide_card_short(rec, v20, base):
    # P2：电子卡日期(card)非空即判激活，跳过 V20 取日（保修日留空待补）；
    #     card=null 一律保留 V20 兜底（耳机/平板不可跳）。
    if base["card"]:
        return "ACT", "", False
    return base["status"], base["end"], True


def decide_combo(rec, v20, base):
    # P3 = P1 + P2：5000 与 card 非空都跳 V20，其余保留 V20。
    if base["code"] == CODE_NOT_FOUND:
        return "NF", "", False
    if base["card"]:
        return "ACT", "", False
    return base["status"], base["end"], True


POLICIES = [
    ("baseline", decide_baseline),
    ("skip5000", decide_skip5000),
    ("card_short", decide_card_short),
    ("combo", decide_combo),
]


def evaluate(rows, out_dir):
    """rows: {sn: {rec, v20, base}}。逐策略比对基准。"""
    summary = {}
    detail = []
    for pname, fn in POLICIES:
        used_v20 = 0
        fatal = []
        end_loss = []
        status_bad = []
        for sn, r in rows.items():
            base = r["base"]
            status, end, used = fn(r["rec"], r["v20"], base)
            used_v20 += int(used)
            if status != base["status"]:
                status_bad.append((sn, base["status"], status, base["name"]))
                if base["status"] == "ACT" and status in ("INACT", "NF"):
                    fatal.append((sn, base["status"], status, base["name"]))
            if base["status"] == "ACT" and base["end"] and status == "ACT" and not end:
                end_loss.append((sn, base["end"], base["name"]))
        n = len(rows)
        summary[pname] = {
            "n": n,
            "v20_calls": used_v20,
            "v20_saved": n - used_v20,
            "v20_saved_pct": round(100.0 * (n - used_v20) / n, 1) if n else 0.0,
            "fatal": len(fatal),
            "end_loss": len(end_loss),
            "status_bad": len(status_bad),
            "status_bad_list": status_bad[:20],
            "fatal_list": fatal[:20],
            "end_loss_list": end_loss[:20],
        }
        detail.append((pname, status_bad, end_loss))

    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "ab_detail.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["sn", "name", "record_code", "card", "v20_code",
                    "base_status", "base_end", "v20_act"] +
                   [c for p, _ in POLICIES for c in (p + "_status", p + "_end", p + "_v20")])
        for sn, r in rows.items():
            b = r["base"]
            row = [sn, b["name"], b["code"], b["card"], b["v20_code"],
                   b["status"], b["end"], b["v20_act"]]
            for pname, fn in POLICIES:
                st, end, used = fn(r["rec"], r["v20"], b)
                row += [st, end, int(used)]
            w.writerow(row)
    return summary, csv_path


# ---------------------------------------------------------------- 真机采集
def settle(tab, gate_sns):
    """复刻 chunk_run.make_settle：非交互登录补全，失败抛 NEED_LOGIN。"""
    ok, _ = C.is_logged_in(tab)
    if not ok:
        tab = C.reload_and_recheck(tab)
        ok, _ = C.is_logged_in(tab)
    if not ok:
        A._sso_click(tab)
        time.sleep(6)
        tab = C.ensure_page(tab, force=True)
        C.wait_page_ready(tab)
        ok, _ = C.gateway_ready(tab, gate_sns, tries=3)
    if ok and not C.gateway_ready(tab, gate_sns, tries=3):
        A._sso_click(tab)
        time.sleep(6)
        tab = C.ensure_page(tab, force=True)
        C.wait_page_ready(tab)
        ok = C.gateway_ready(tab, gate_sns, tries=3)
    if not ok:
        raise SystemExit("NEED_LOGIN")
    return tab


def collect(tab, sns):
    """分批采 RECORD 与基准全量 V20，返回 {sn: {rec, v20, base}}。"""
    rows = {}
    batch = 50
    for i in range(0, len(sns), batch):
        chunk = sns[i:i + batch]
        recs = dict(C.batch_fetch(tab, C.API_RECORD,
                                   [{"key": s, "body": C.record_body(s)} for s in chunk]))
        codes = [str(v.get("responseCode")) for v in recs.values()]
        bad = [c for c in codes if c not in ("200", CODE_NOT_FOUND)]
        if bad:
            raise RuntimeError("RECORD 批量异常：%s" % ",".join(bad[:3]))
        v20 = dict(C.batch_fetch(tab, C.API_RIGHT_V20,
                                 [{"key": s, "body": C.right_body(s)} for s in chunk]))
        for sn in chunk:
            rec = recs.get(sn, {})
            vv = v20.get(sn, {})
            rows[sn] = {"rec": rec, "v20": vv, "base": classify(rec, vv)}
        print("  采集 %d/%d" % (min(i + batch, len(sns)), len(sns)), flush=True)
    return rows


def run_real(a):
    items = A.parse_csv(open(a.input, encoding="utf-8").read())
    uniq, seen = [], set()
    for _r, sn, _b in items:
        if sn and sn not in seen:
            seen.add(sn)
            uniq.append(sn)
    uniq = uniq[:a.limit]
    if not uniq:
        sys.exit("小样为空：%s" % a.input)

    C.read_doc = lambda: items  # noqa: E731
    C.write_back = lambda values: None  # noqa: E731  只读，不真写表
    C.launch_browser = A.patched_launch_browser

    C.launch_browser()
    tab = C.fresh_tab()
    C.wait_page_ready(tab)
    tab = C.ensure_page(tab, force=True)
    tab = settle(tab, uniq[:8])

    t0 = time.time()
    rows = collect(tab, uniq)
    summary, csv_path = evaluate(rows, a.out)
    print("\n=== A/B 汇总（小样 %d，采集 %.1fs）===" % (len(rows), time.time() - t0))
    for pname, s in summary.items():
        print("[%s] V20 调用 %d（省 %d / %.1f%%）｜致命误判 %d｜保修日丢失 %d｜status 不一致 %d"
              % (pname, s["v20_calls"], s["v20_saved"], s["v20_saved_pct"],
                 s["fatal"], s["end_loss"], s["status_bad"]))
        for sn, b, x, name in s["status_bad_list"][:5]:
            print("    差异 %s 基准=%s 策略=%s %s" % (sn, b, x, name))
    print("\n明细：%s" % csv_path)
    bad = [p for p, s in summary.items() if s["fatal"] > 0]
    if bad:
        print("\n⚠ 策略 %s 存在致命误判（基准激活被漏判），不可上生产。" % ",".join(bad))
        return 2
    return 0


# ---------------------------------------------------------------- 离线自检
def mock_rec(code, card="", name=""):
    return {"responseCode": code,
            "responseData": {"deviceRecord": {"electronicCardDate": card,
                                              "offeringName": name}}}


def mock_v20(end="", act=False):
    if act:
        return {"responseCode": "200", "responseData": {"right": [
            {"displayName": "电子三包凭证", "privilegeInfoList": [{
                "serviceCatCode": "BS03", "endDate": end, "sceneText": "",
                "warrStatus": "W", "descSelfTypeCode": "BS03"}],
            {"displayName": "其他", "privilegeInfoList": []}]}}
    if end:
        return {"responseCode": "200", "responseData": {"right": [{
            "displayName": "电子三包凭证", "privilegeInfoList": [{
                "serviceCatCode": "BS03", "endDate": end, "sceneText": "未查询到",
                "warrStatus": "OOW", "descSelfTypeCode": "BS03-01"}]}]}}
    return {"responseCode": "200", "responseData": {"right": []}}


def selftest():
    cases = {
        # 1 激活手机：card + V20 权益
        "ACT_PHONE": (mock_rec("200", "2026-12-21", "Mate 60"), mock_v20("2027/12/21", True)),
        # 2 未激活真机：card=null，V20 默认截止日、未激活
        "INACT_PHONE": (mock_rec("200", "", "Pura 70"), mock_v20("2027/12/21", False)),
        # 3 耳机：card=null，全靠 V20 兜底确认激活
        "ACT_BUDS": (mock_rec("200", "", "FreeBuds"), mock_v20("2027/06/01", True)),
        # 4 查无此机：5000，V20 空
        "NF_BAD": (mock_rec("5000", ""), mock_v20()),
        # 5 硬故障：ERR → PEND
        "PEND_ERR": (mock_rec("ERR"), mock_v20()),
    }
    rows = {k: {"rec": r, "v20": v, "base": classify(r, v)} for k, (r, v) in cases.items()}
    summary, _ = evaluate(rows, "/tmp/qa_ab_selftest")

    expect = {"ACT_PHONE": "ACT", "INACT_PHONE": "INACT", "ACT_BUDS": "ACT",
              "NF_BAD": "NF", "PEND_ERR": "PEND"}
    for k, st in expect.items():
        got = rows[k]["base"]["status"]
        assert got == st, "%s 基准期望 %s 实得 %s" % (k, st, got)

    cs = summary["card_short"]
    assert cs["fatal"] == 0, "card_short 不应漏判激活：%s" % cs["fatal_list"]
    assert cs["end_loss"] == 1 and cs["end_loss_list"][0][0] == "ACT_PHONE", \
        "card_short 应丢 1 条激活手机保修日：%s" % cs["end_loss_list"]
    cb = summary["combo"]
    assert cb["fatal"] == 0 and cb["end_loss"] == 1, \
        "combo 应零漏判、丢 1 条保修日：%s" % cb
    assert summary["skip5000"]["fatal"] == 0 and summary["skip5000"]["end_loss"] == 0
    assert summary["baseline"]["status_bad"] == 0 and summary["baseline"]["v20_calls"] == 5

    print("SELFTEST OK")
    for pname, s in summary.items():
        print("[%s] v20=%d 致命=%d 日损=%d 不一致=%d" %
              (pname, s["v20_calls"], s["fatal"], s["end_loss"], s["status_bad"]))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="input.csv")
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--out", default="/tmp/qa_ab")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    return run_real(a)


if __name__ == "__main__":
    sys.exit(main())
