#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从当前 Agent 会话的 trajectory.jsonl 中提取目标表最近一次全量
get_cell_data 的 csv_data，原样裁掉尾部空行后写成 input.csv，避免手抄。

规模口径：A 列串号每天变化，有时约 200 个、有时多达 5000 个。因此本脚本
**不把任何固定行数/SHA 当校验门槛**；快照行数/SHA 仅为当天信息提示。
每次以当次 MCP 实时读为准。

为什么需要它：腾讯文档 MCP 只对 Agent 开放，独立脚本不能直接读表；Agent 用 MCP 读完后，
结果会落进云端 Agent 所在机器的 trajectory.jsonl。本脚本把其中属于目标表的 csv_data
确定性地抽出来落盘给 runner。

两道防误抓保险（跨所有会话 glob 时尤其重要，VM 上还有别的业务表）：
  1) 精确关联：assistant 的工具调用参数里带 file_id/sheet_id，
     用 tool_call_id 与 tool 结果行关联，只接受目标 file_id 的读表结果；
  2) 领域过滤（关联不到时兜底）：表头须含「串号」「保修」，且 ≥90% 数据行首列匹配
     华为串号正则，否则判定为别的表并拒绝写入。

用法：
  python3 extract_csv.py [--out input.csv] [--trajectory /path/to/trajectory.jsonl]
                         [--file-id <file-id>] [--sheet-id <sheet-id>] [--bound 20000]
退出码：0=成功；2=未找到目标读结果；3=数据逼近读边界疑似截断（需加大 end_row 重读）。
"""
import argparse
import csv
import glob
import hashlib
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOTS = [
    "/home/user/.doubao/agent_mode/workspace/.sessions",
    os.path.expanduser(
        "~/Library/Application Support/DoubaoWork/Default/.doubaowork/agent_mode/workspace/.sessions"),
]
DEFAULT_FILE_ID = os.environ.get("HW_FILE_ID", "")
DEFAULT_SHEET_ID = os.environ.get("HW_SHEET_ID", "")
READ_BOUND_DEFAULT = 20000
SN_RE = re.compile(r"^[0-9A-Za-z]{12,}$")
# 大结果被 MCP 持久化到 system/tool-results/*.txt 时，trajectory 里只剩这个指针。
PERSIST_PATH_RE = re.compile(r"Full output saved to:\s*(\S+\.txt)")


def find_trajectories():
    files = []
    for root in ROOTS:
        files += glob.glob(os.path.join(root, "*", "agents", "*", "system", "trajectory.jsonl"))
    return sorted(set(files), key=lambda p: os.path.getmtime(p), reverse=True)


def _as_dict(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return None
    return None


def build_call_meta(path):
    """tool_call_id -> {file_id, sheet_id, tool}。扫描 assistant 行的工具调用。"""
    meta = {}
    try:
        f = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return meta
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if not isinstance(o, dict) or o.get("role") != "assistant":
                continue
            for c in (o.get("tool_calls") or []):
                if not isinstance(c, dict):
                    continue
                cid = c.get("id")
                fn = c.get("function") or {}
                name = fn.get("name") or ""
                args = _as_dict(fn.get("arguments")) or {}
                params = args.get("params") if isinstance(args.get("params"), dict) else args
                if not cid:
                    continue
                meta[cid] = {
                    "tool": name,
                    "file_id": params.get("file_id"),
                    "sheet_id": params.get("sheet_id"),
                }
    return meta


def iter_tool_results(path):
    """yield (line_no, tool_call_id, content_text) for role=tool 行。"""
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if not isinstance(o, dict) or o.get("role") != "tool":
                continue
            c = o.get("content")
            text = None
            if isinstance(c, str):
                text = c
            elif isinstance(c, list):
                parts = []
                for b in c:
                    if isinstance(b, str):
                        parts.append(b)
                    elif isinstance(b, dict) and isinstance(b.get("text"), str):
                        parts.append(b["text"])
                if parts:
                    text = "\n".join(parts)
            if text is not None:
                yield ln, o.get("tool_call_id"), text


def parse_csv_candidate(text):
    s = text.strip()
    obj = None
    try:
        obj = json.loads(s)
    except Exception:
        i = s.find('{"cells"')
        if i >= 0:
            try:
                obj = json.loads(s[i:])
            except Exception:
                obj = None
    if not (isinstance(obj, dict) and isinstance(obj.get("csv_data"), str)):
        return None
    csv_text = obj["csv_data"]
    rows = list(csv.reader(io.StringIO(csv_text)))
    data = [r for r in rows[1:] if r and (r[0].strip() or (len(r) > 1 and r[1].strip()))]
    sns = [r[0].strip().strip("'\"").strip() for r in data if r and r[0].strip().strip("'\"")]
    return {"csv": csv_text, "rows": len(data), "sns": sns, "rows_raw": rows}


def looks_like_activation_sheet(cand):
    """领域兜底过滤：表头含 串号/保修，且绝大多数数据行首列是华为串号。"""
    rows = cand["rows_raw"]
    if not rows:
        return False
    header = [(c or "").strip() for c in rows[0]]
    h0 = header[0] if header else ""
    h1 = header[1] if len(header) > 1 else ""
    if "串号" not in h0 or "保修" not in h1:
        return False
    sns = cand["sns"]
    if len(sns) < 50:
        return False
    good = sum(1 for s in sns if SN_RE.match(s))
    return good / max(1, len(sns)) >= 0.9


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "input.csv"))
    ap.add_argument("--trajectory", default=None)
    ap.add_argument("--file-id", default=DEFAULT_FILE_ID)
    ap.add_argument("--sheet-id", default=DEFAULT_SHEET_ID)
    ap.add_argument("--bound", type=int, default=READ_BOUND_DEFAULT,
                    help="本次 MCP csv 读使用的 end_row，用于截断保护（默认 20000）")
    a = ap.parse_args()

    paths = [a.trajectory] if a.trajectory else find_trajectories()
    if not paths:
        print("未找到 trajectory.jsonl；可用 --trajectory 指定，或改用 Write 手工落盘。")
        return 2

    candidates = {}

    def consider(identity, strength, mtime, ln, source_path, cand, matched_by):
        rec = {
            "rows": cand["rows"], "mtime": mtime, "ln": ln,
            "path": source_path, "cand": cand, "matched_by": matched_by,
            "strength": strength,
        }
        old = candidates.get(identity)
        if old is None or strength > old["strength"] or (
            strength == old["strength"] and (mtime, ln) > (old["mtime"], old["ln"])
        ):
            candidates[identity] = rec

    for p in paths:
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            continue
        meta = build_call_meta(p)
        for ln, cid, text in iter_tool_results(p):
            cand = parse_csv_candidate(text)
            source_path = p
            persisted = False
            if not cand:
                pm = PERSIST_PATH_RE.search(text or "")
                if pm:
                    pers_path = pm.group(1)
                    try:
                        with open(pers_path, encoding="utf-8", errors="replace") as fh:
                            cand = parse_csv_candidate(fh.read())
                        if cand:
                            source_path = pers_path
                            persisted = True
                    except OSError:
                        cand = None
            if not cand:
                continue
            m = meta.get(cid) or {}
            fid, sid = m.get("file_id"), m.get("sheet_id")
            # 保险1：tool_call_id 精确关联到目标 file_id/sheet_id
            if fid == a.file_id and (not a.sheet_id or sid in (None, a.sheet_id)):
                matched_by, strength = "file_id", 2
            # 保险2：领域特征兜底（关联不到 file_id 时，如落盘文件/跨会话）
            elif fid is None and looks_like_activation_sheet(cand):
                matched_by, strength = "domain", 1
            else:
                continue
            if persisted:
                identity = "persist:" + os.path.realpath(source_path)
            else:
                identity = "inline:" + os.path.realpath(p) + ":" + str(ln)
            consider(identity, strength, mtime, ln, source_path, cand, matched_by)

    # 兜底：直接扫各会话 system/tool-results/*.txt 落盘大结果
    persisted_files = []
    for root in ROOTS:
        persisted_files += glob.glob(
            os.path.join(root, "*", "agents", "*", "system", "tool-results", "*.txt")
        )
    for fp in sorted(set(persisted_files)):
        try:
            mt = os.path.getmtime(fp)
            with open(fp, encoding="utf-8", errors="replace") as fh:
                cand = parse_csv_candidate(fh.read())
        except OSError:
            continue
        if not cand or not looks_like_activation_sheet(cand):
            continue
        consider("persist:" + os.path.realpath(fp), 1, mt, 0, fp, cand, "domain-persisted")

    if not candidates:
        print("未在 trajectory 中找到目标表(%s/%s)的 get_cell_data csv_data。" %
              (a.file_id, a.sheet_id))
        print("请确认：①本轮已用 MCP 全量读表(start_row=0,end_row=%d,return_csv=true)；"
              "②必要时用 --trajectory 显式指定本会话轨迹。" % a.bound)
        return 2

    best = max(candidates.values(), key=lambda r: (r["mtime"], r["ln"], r["rows"]))
    rows, _mtime, ln, path, cand, matched_by = (
        best["rows"], best["mtime"], best["ln"], best["path"], best["cand"], best["matched_by"])

    lines = cand["csv"].split("\n")
    while lines and (not lines[-1].strip() or set(lines[-1].strip()) <= {",", " ", "\t"}):
        lines.pop()
    clean_csv = "\n".join(lines) + "\n"
    with open(a.out, "w", encoding="utf-8", newline="") as f:
        f.write(clean_csv)

    clean_rows = list(csv.reader(io.StringIO(clean_csv)))
    last_phys = 0
    for idx, r in enumerate(clean_rows):
        a0 = r[0].strip() if len(r) > 0 else ""
        b1 = r[1].strip() if len(r) > 1 else ""
        if a0 or b1:
            last_phys = idx

    sha = hashlib.sha256("\n".join(cand["sns"]).encode("utf-8")).hexdigest()[:16]
    print("匹配方式:", matched_by, "| 来源:", path, "line", ln)
    print("写入:", a.out)
    print("非空行(A或B):", rows, "| A列串号:", len(cand["sns"]),
          "| 去重串号:", len(set(cand["sns"])), "| SHA:", sha)
    print("末物理行 LAST_PHYSICAL_ROW=%d（写前/写后结构化读 end_row 用 %d）"
          % (last_phys, last_phys + 2))
    print("首:", cand["sns"][0] if cand["sns"] else "-",
          "| 尾:", cand["sns"][-1] if cand["sns"] else "-")
    if a.bound and last_phys >= a.bound - 5:
        print("✗ TRUNCATION_RISK：末物理行 %d 已逼近读边界 end_row=%d，可能截断。"
              "请用更大 end_row（如 %d）重新 get_cell_data 后再提取。"
              % (last_phys, a.bound, a.bound * 2))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
