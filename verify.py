#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查激活 · 写前/写后校验（纯标准库，复用 extract_csv 的 trajectory 扫描）。

pre  ：写表前。从 trajectory 找最新一次结构化 get_cell_data(return_csv=false) 结果，
       用 cells[].row 显式物理行号核对 input.csv / output_vm.json 的 changed_values，
       全部通过后把待写 payload 落盘 write_payload.json。
post ：写表后。找最新一次结构化回读，逐行比对 write_payload.json 的 row->string_value，
       并复核 A 列串号未被改动。

用法：
  python3 verify.py pre  [--trace <trace_id>] [--input input.csv] [--output output_vm.json]
  python3 verify.py chunks [--payload write_payload.json] [--size 200] [--dir chunks]
  python3 verify.py post [--trace <trace_id>] [--payload write_payload.json] [--input input.csv]
退出码：0=通过；2=校验失败（pre 失败时不生成 payload，禁止写表）。
"""
import argparse
import csv
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import extract_csv as E  # noqa: E402

FILE_ID = E.DEFAULT_FILE_ID
SHEET_ID = E.DEFAULT_SHEET_ID
DEFAULT_CHUNK = 200
# 混合写通道（测试表预研通过，方案B）：
# changed<=OP_THRESHOLD 走已验证的 set_range_value（一次调用）；
# changed>OP_THRESHOLD 走 operate_sheet 紧凑二维数组（RUNS 连续段 + 先 @ 文本格式）。
OP_THRESHOLD = 200
OP_CHUNK = 800
OP_DIR = os.path.join(HERE, "op_chunks")


def norm(s):
    """串号归一：去首尾空白/制表符/引号（MCP 单元格里可能带 \t）。"""
    if s is None:
        return ""
    return str(s).strip().strip("'\"").strip()


def _header_is_activation(obj):
    """领域兜底：row0 表头须为 串号 / 保修日期，避免抓到别的表的结构化读。"""
    h = {}
    for c in obj.get("cells", []):
        if c.get("row") == 0 and c.get("col") in (0, 1):
            h[c["col"]] = str(c.get("string_value", ""))
    return "串号" in h.get(0, "") and "保修" in h.get(1, "")


def _is_cells_obj(obj):
    return isinstance(obj, dict) and isinstance(obj.get("cells"), list) and bool(obj["cells"])


def find_structured(trace=None):
    """找目标表最新一次结构化读（cells 非空）。

    两个来源：①trajectory 内联 tool 结果（带 tool_call_id→file_id 精确关联）；
    ②system/tool-results 下被持久化的大结果（trajectory 里只剩指针，用表头领域特征兜底）。
    显式 --trace 时不做领域过滤。
    """
    cands = []

    def add(path, ln, mt, obj, fid_ok):
        if not _is_cells_obj(obj):
            return
        if trace and obj.get("trace_id") != trace:
            return
        if not trace and not fid_ok and not _header_is_activation(obj):
            return
        cands.append({"path": path, "ln": ln, "mtime": mt,
                      "trace": obj.get("trace_id"), "obj": obj})

    for p in E.find_trajectories():
        try:
            meta = E.build_call_meta(p)
        except Exception:
            meta = {}
        try:
            mt = os.path.getmtime(p)
        except OSError:
            mt = 0
        for ln, cid, text in E.iter_tool_results(p):
            try:
                obj = json.loads(text)
            except Exception:
                continue
            m = meta.get(cid) or {}
            fid_ok = (not m.get("file_id")) or m.get("file_id") == FILE_ID
            sid_ok = (not m.get("sheet_id")) or m.get("sheet_id") == SHEET_ID
            add(p, ln, mt, obj, fid_ok and sid_ok)

    persisted = []
    for root in E.ROOTS:
        persisted += glob.glob(os.path.join(
            root, "*", "agents", "*", "system", "tool-results", "*.txt"))
    for fp in set(persisted):
        try:
            mt = os.path.getmtime(fp)
            raw = open(fp, encoding="utf-8", errors="replace").read().strip()
            obj = json.loads(raw)
        except Exception:
            i = raw.find("{")
            if i < 0:
                continue
            try:
                obj = json.loads(raw[i:])
            except Exception:
                continue
        add(fp, 0, mt, obj, False)

    if not cands:
        return None
    best = {}
    for c in cands:
        t = c["trace"] or c["path"]
        if t not in best or (c["mtime"], c["ln"]) > (best[t]["mtime"], best[t]["ln"]):
            best[t] = c
    out = sorted(best.values(), key=lambda x: (x["mtime"], x["ln"]))
    return out[-1]


def _cell_text(c):
    """取单元格文本：STRING 用 string_value；NUMBER 用 number_value。
    15 位 IMEI 被表格存成 NUMBER（string_value 为空），必须回退 number_value。
    空单元格 value_type="" 且 number_value=0，绝不能把这个 0 当成值。"""
    vt = str(c.get("value_type") or "").upper()
    if vt == "NUMBER":
        nv = c.get("number_value")
        if nv is None:
            return ""
        if isinstance(nv, float):
            return str(int(nv)) if nv.is_integer() else repr(nv)
        return str(nv)
    sv = c.get("string_value")
    if sv not in (None, ""):
        return str(sv)
    if vt == "BOOL":
        return "TRUE" if c.get("bool_value") else "FALSE"
    return ""


def maps_from_cells(obj):
    a, b = {}, {}
    for c in obj.get("cells", []):
        r, col = c.get("row"), c.get("col")
        if r is None:
            continue
        sv = _cell_text(c)
        if col == 0:
            a[r] = sv
        elif col == 1:
            b[r] = sv
    return a, b


def load_input(path):
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    sn_by_row, b_by_row = {}, {}
    for row0, r in enumerate(rows[1:], start=1):  # 跳过表头，保留物理下标
        a = norm(r[0]) if len(r) > 0 else ""
        b = r[1].strip() if len(r) > 1 else ""
        if a:
            sn_by_row[row0] = a
        b_by_row[row0] = b
    return sn_by_row, b_by_row


def write_chunks(payload, size, outdir):
    """把 changed_values 拆成 chunk_XXX.json，每个文件是 set_range_value 的完整 params。"""
    os.makedirs(outdir, exist_ok=True)
    for old in glob.glob(os.path.join(outdir, "chunk_*.json")):
        try:
            os.remove(old)
        except OSError:
            pass
    manifest = []
    for i in range(0, len(payload), size):
        idx = i // size
        chunk = payload[i:i + size]
        fn = os.path.join(outdir, "chunk_%03d.json" % idx)
        params = {"file_id": FILE_ID, "sheet_id": SHEET_ID, "values": chunk}
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(params, f, ensure_ascii=False, separators=(",", ":"))
        rows = [v.get("row") for v in chunk if v.get("row") is not None]
        manifest.append({
            "idx": idx, "count": len(chunk),
            "rmin": min(rows) if rows else None, "rmax": max(rows) if rows else None,
            "bytes": os.path.getsize(fn), "file": fn,
        })
    return manifest


# operate_sheet 紧凑通道的沙箱脚本模板（测试表实测）：
#  1) 工具参数必须显式带 file_id+sheet_id，脚本内 getSheetById 双保险；
#  2) JS getRange 为 1-based，MCP changed_values.row 为 0-based，故 start+1；
#  3) 裸 setValues 会把日期/数字串自动转型，必须先 setNumberFormat('@') 再写；
#  4) setValues 不会自动扩行（越界报 608698），故按 getLastRow() 末尾追加 insertRows 兜底；
#  5) 脚本内即时回读可能在大插入后撞后端读超时，只做尽力抽样，权威校验靠写后 MCP+post。
OP_JS_TEMPLATE = r"""const R={};
try{
 const ss=SpreadsheetApp.getActiveSpreadsheet();
 const sh=ss.getSheetById(__SHEET__)||ss.getActiveSheet();
 const RUNS=__RUNS__;
 let need=0;
 for(let i=0;i<RUNS.length;i++){const end=RUNS[i][0]+RUNS[i][1].length;if(end>need){need=end;}}
 const cur=sh.getLastRow();
 if(cur<need){try{sh.insertRows(cur+1,need-cur);R.inserted=need-cur;}catch(e){R.insertErr=String(e&&e.message||e);}}
 let written=0;
 for(let k=0;k<RUNS.length;k++){
   const start=RUNS[k][0], vals=RUNS[k][1], n=vals.length;
   const rg=sh.getRange(start+1,2,n,1);
   rg.setNumberFormat('@');
   rg.setValues(vals.map(function(x){return [x];}));
   written+=n;
 }
 R.written=written;R.runs=RUNS.length;R.lastRow=sh.getLastRow();
 try{
   const f=RUNS[0],l=RUNS[RUNS.length-1];
   const fv=sh.getRange(f[0]+1,2,1,1).getValues()[0][0];
   const lv=sh.getRange(l[0]+l[1].length,2,1,1).getValues()[0][0];
   R.sample={first:fv,last:lv};
   R.sampleOk=(String(fv)===String(f[1][0])&&String(lv)===String(l[1][l[1].length-1]));
 }catch(e){R.sampleErr=String(e&&e.message||e);}
 R.ok=true;
}catch(e){R.ok=false;R.err=String(e&&(e.stack||e.message)||e);}
console.log('OP_CHUNK_RESULT '+JSON.stringify(R));
"""


def group_runs(entries):
    """把已按 row 排序的 changed_value 聚成连续段 [[start0,[v,...]], ...]（row 连续才合并）。"""
    runs = []
    for v in entries:
        r = v["row"]
        val = v.get("string_value", "")
        if runs and r == runs[-1][0] + len(runs[-1][1]):
            runs[-1][1].append(val)
        else:
            runs.append([r, [val]])
    return runs


def build_op_js(runs, sheet_id=SHEET_ID):
    """由连续段生成完整 operate_sheet js_script（数据用 json.dumps，天然是合法 JS 字面量）。"""
    runs_lit = json.dumps(runs, ensure_ascii=False, separators=(",", ":"))
    return (OP_JS_TEMPLATE
            .replace("__SHEET__", json.dumps(sheet_id, ensure_ascii=False))
            .replace("__RUNS__", runs_lit))


def write_op_chunks(cv, size, outdir, file_id=FILE_ID, sheet_id=SHEET_ID):
    """把 changed_values 拆成 op_chunk_XXX.json，每个文件就是 operate_sheet 的完整 params。"""
    os.makedirs(outdir, exist_ok=True)
    for old in glob.glob(os.path.join(outdir, "op_chunk_*.json")):
        try:
            os.remove(old)
        except OSError:
            pass
    cv_sorted = sorted(cv, key=lambda x: x.get("row", 0))
    manifest = []
    idx = 0
    for i in range(0, len(cv_sorted), size):
        block = cv_sorted[i:i + size]
        runs = group_runs(block)
        js = build_op_js(runs, sheet_id)
        params = {"file_id": file_id, "sheet_id": sheet_id, "js_script": js}
        fn = os.path.join(outdir, "op_chunk_%03d.json" % idx)
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(params, f, ensure_ascii=False, separators=(",", ":"))
        rows = [v["row"] for v in block]
        manifest.append({
            "idx": idx, "count": len(block), "runs": len(runs),
            "rmin": min(rows), "rmax": max(rows),
            "bytes": os.path.getsize(fn), "file": fn,
        })
        idx += 1
    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"file_id": file_id, "sheet_id": sheet_id, "chunk_size": size,
                   "total": len(cv_sorted), "chunks": manifest},
                  f, ensure_ascii=False, indent=2)
    return manifest


def cmd_pre(a):
    cand = find_structured(a.trace)
    if not cand:
        print("✗ 未找到目标表的结构化读结果（return_csv=false, cells 非空）。")
        print("  请先在本轮调一次 get_cell_data(return_csv=false)，或用 --trace 指定。")
        return 2
    obj = cand["obj"]
    A, B = maps_from_cells(obj)
    sn_by_row, b_by_row = load_input(a.input)
    out = json.load(open(a.output, encoding="utf-8"))
    cv = out.get("changed_values", [])

    errors, warns = [], []
    a_data = {r: norm(v) for r, v in A.items() if r != 0 and norm(v)}
    if set(a_data.keys()) != set(sn_by_row.keys()):
        only_struct = sorted(set(a_data) - set(sn_by_row))[:10]
        only_csv = sorted(set(sn_by_row) - set(a_data))[:10]
        errors.append("A 列行集合不一致：结构化多出 %s；CSV 多出 %s" % (only_struct, only_csv))
    else:
        for r in sorted(sn_by_row):
            if a_data.get(r) != sn_by_row[r]:
                errors.append("row%d 串号不一致：结构化[%s] vs CSV[%s]"
                              % (r, a_data.get(r), sn_by_row[r]))
                if len([e for e in errors if "串号不一致" in e]) >= 5:
                    break
    seen_rows = set()
    for v in cv:
        r = v.get("row")
        if v.get("col") != 1 or v.get("value_type") != "STRING":
            errors.append("changed_value 字段异常: %r" % v)
            continue
        if r in seen_rows:
            errors.append("changed_values 行号重复: row%s" % r)
        seen_rows.add(r)
        newv = norm(v.get("string_value"))
        if newv == "":
            if r in a_data:
                errors.append("changed row%s 新值为空但 A 列仍有串号（会误清结果）" % r)
            elif str(B.get(r, "")).strip() == "":
                warns.append("changed row%s 为清空值但 B 列本就为空（冗余，可忽略）" % r)
        else:
            if r not in a_data:
                errors.append("changed row%s 在结构化 A 列不存在" % r)
    for r in sn_by_row:
        if str(B.get(r, "")).strip() != b_by_row.get(r, ""):
            warns.append("row%d B 列在两次读之间变化（可能有人正在编辑）：CSV[%s] vs 结构化[%s]"
                         % (r, b_by_row.get(r, "")[:20], str(B.get(r, ""))[:20]))
    from collections import Counter
    def _cat(t):
        if "查无此机" in t:
            return "查无此机"
        if "未激活" in t:
            return "未激活"
        if "待核" in t:
            return "待核"
        return "已激活"
    cat = Counter(_cat(v.get("string_value", "")) for v in cv)
    last_row = max(a_data.keys()) if a_data else 0
    for r, bv in B.items():
        if r != 0 and norm(bv) and r > last_row:
            last_row = r

    print("结构化读 trace:", cand["trace"], "| 来源 line", cand["ln"])
    print("input.csv A列行:", len(sn_by_row), "| changed_values:", len(cv),
          "| 分类:", dict(cat), "| 末物理行:", last_row)
    if warns:
        print("⚠ 告警（不阻断）:")
        for w in warns[:10]:
            print("  -", w)
    if errors:
        print("✗ 写前校验失败，禁止写表：")
        for e in errors[:20]:
            print("  -", e)
        return 2

    payload = json.dumps(cv, ensure_ascii=False, separators=(",", ":"))
    with open(a.payload, "w", encoding="utf-8") as f:
        f.write(payload)
    import hashlib
    sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    print("✓ PRE_VERIFY_OK | payload 字节 %d | sha256_16 %s | 已写 %s"
          % (len(payload.encode()), sha, a.payload))
    print("LAST_ROW=%d" % last_row)
    if len(cv) <= a.chunk_size or a.print_payload:
        print("PAYLOAD_BEGIN")
        print(payload)
        print("PAYLOAD_END")
    else:
        manifest = write_chunks(cv, a.chunk_size, a.chunks_dir)
        print("CHUNKED_WRITE：changed=%d 行 > chunk_size=%d，已拆 %d 块（每块≤%d 行）。"
              % (len(cv), a.chunk_size, len(manifest), a.chunk_size))
        for m in manifest:
            print("CHUNK %03d/%03d rows=%s..%s count=%d bytes=%d file=%s"
                  % (m["idx"], len(manifest) - 1, m["rmin"], m["rmax"],
                     m["count"], m["bytes"], m["file"]))
        print("兜底通道 set_range_value：逐块 Read 对应 chunk 文件，把文件 JSON 整体作为 params。")
        if len(cv) > a.op_threshold:
            opm = write_op_chunks(cv, a.op_chunk_size, a.op_dir)
            print("OP_WRITE（推荐主通道 operate_sheet 紧凑数组）：changed=%d > 阈值 %d，"
                  "已生成 %d 个 op 块（每块≤%d 行）到 %s。"
                  % (len(cv), a.op_threshold, len(opm), a.op_chunk_size, a.op_dir))
            for m in opm:
                print("OP_CHUNK %03d/%03d rows=%s..%s count=%d runs=%d bytes=%d file=%s"
                      % (m["idx"], len(opm) - 1, m["rmin"], m["rmax"],
                         m["count"], m["runs"], m["bytes"], m["file"]))
        else:
            print("写表：逐块 Read 对应 chunk 文件，把文件 JSON 整体作为 set_range_value 的 params；"
                  "全部写完后再做写后回读 + verify.py post。")
    return 0


def cmd_chunks(a):
    payload = json.load(open(a.payload, encoding="utf-8"))
    if not isinstance(payload, list):
        print("✗ payload 不是数组：%s" % a.payload)
        return 2
    manifest = write_chunks(payload, a.size, a.dir)
    print("已拆 %d 块 -> %s（每块≤%d 行）" % (len(manifest), a.dir, a.size))
    for m in manifest:
        print("CHUNK %03d/%03d rows=%s..%s count=%d bytes=%d file=%s"
              % (m["idx"], len(manifest) - 1, m["rmin"], m["rmax"],
                 m["count"], m["bytes"], m["file"]))
    return 0


def cmd_opchunks(a):
    payload = json.load(open(a.payload, encoding="utf-8"))
    if not isinstance(payload, list):
        print("✗ payload 不是数组：%s" % a.payload)
        return 2
    manifest = write_op_chunks(payload, a.size, a.dir, a.file_id, a.sheet_id)
    print("已生成 %d 个 operate_sheet 块 -> %s（每块≤%d 行，file=%s sheet=%s）"
          % (len(manifest), a.dir, a.size, a.file_id, a.sheet_id))
    for m in manifest:
        print("OP_CHUNK %03d/%03d rows=%s..%s count=%d runs=%d bytes=%d file=%s"
              % (m["idx"], len(manifest) - 1, m["rmin"], m["rmax"],
                 m["count"], m["runs"], m["bytes"], m["file"]))
    return 0


def cmd_post(a):
    cand = find_structured(a.trace)
    if not cand:
        print("✗ 未找到写后结构化回读结果；请先调 get_cell_data(return_csv=false) 再 post。")
        return 2
    obj = cand["obj"]
    A, B = maps_from_cells(obj)
    payload = json.load(open(a.payload, encoding="utf-8"))
    exp = {v["row"]: v["string_value"] for v in payload}
    sn_by_row, _ = load_input(a.input)

    mism, missing = [], []
    for r, want in exp.items():
        got = B.get(r)
        if got is None:
            missing.append(r)
        elif str(got) != want:
            mism.append((r, want, got))
    a_data = {r: norm(v) for r, v in A.items() if r != 0 and norm(v)}
    a_bad = [r for r in sn_by_row if a_data.get(r) != sn_by_row[r]]
    from collections import Counter
    def _catp(t):
        if "查无此机" in t:
            return "查无此机"
        if "未激活" in t:
            return "未激活"
        if "待核" in t:
            return "待核"
        return "已激活"
    cat = Counter(_catp(str(B.get(r, ""))) for r in exp)
    print("回读 trace:", cand["trace"], "| 校验 payload 行数:", len(exp), "| 分类:", dict(cat))
    print("不一致:", len(mism), mism[:10])
    print("缺失:", missing[:10], "| A 列被改的行:", a_bad[:10])
    ok = not mism and not missing and not a_bad
    print("POST_VERIFY_OK" if ok else "✗ POST_VERIFY_FAIL")
    return 0 if ok else 2


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("pre")
    p1.add_argument("--trace", default=None)
    p1.add_argument("--input", default=os.path.join(HERE, "input.csv"))
    p1.add_argument("--output", default=os.path.join(HERE, "output_vm.json"))
    p1.add_argument("--payload", default=os.path.join(HERE, "write_payload.json"))
    p1.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK)
    p1.add_argument("--chunks-dir", default=os.path.join(HERE, "chunks"))
    p1.add_argument("--op-threshold", type=int, default=OP_THRESHOLD)
    p1.add_argument("--op-chunk-size", type=int, default=OP_CHUNK)
    p1.add_argument("--op-dir", default=OP_DIR)
    p1.add_argument("--print-payload", action="store_true")
    p1.set_defaults(func=cmd_pre)

    pc = sub.add_parser("chunks")
    pc.add_argument("--payload", default=os.path.join(HERE, "write_payload.json"))
    pc.add_argument("--size", type=int, default=DEFAULT_CHUNK)
    pc.add_argument("--dir", default=os.path.join(HERE, "chunks"))
    pc.set_defaults(func=cmd_chunks)

    po = sub.add_parser("opchunks")
    po.add_argument("--payload", default=os.path.join(HERE, "write_payload.json"))
    po.add_argument("--size", type=int, default=OP_CHUNK)
    po.add_argument("--dir", default=OP_DIR)
    po.add_argument("--file-id", default=FILE_ID)
    po.add_argument("--sheet-id", default=SHEET_ID)
    po.set_defaults(func=cmd_opchunks)

    p2 = sub.add_parser("post")
    p2.add_argument("--trace", default=None)
    p2.add_argument("--input", default=os.path.join(HERE, "input.csv"))
    p2.add_argument("--payload", default=os.path.join(HERE, "write_payload.json"))
    p2.set_defaults(func=cmd_post)
    a = ap.parse_args()
    sys.exit(a.func(a))


if __name__ == "__main__":
    main()
