#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
紧凑令牌流 operate_sheet 分块生成器（零手抄真值）。
- 输入 write_payload.json：[{row(0-based MCP), col:1, value_type, string_value}, ...]
- 编码：两个固定文案 -> 保留大写令牌 UUUU / NNNN；日期 YYYY/M/D -> YYMMDD 整数的
  小写 36 进制、固定 4 字符。每 4 字符一行，JS 端纯算术解码（无时区/Date 依赖）。
- 每块 js_script 单行、内部只用单引号、断言零双引号；带 charCode 校验和，
  JS 端解码后先比对 count/checksum，通过才 setNumberFormat('@')+setValues，失败不落表。
- 文件即 operate_sheet 完整 params（单行 JSON），模型 Read 后整体作为 params 内联。
"""
import json, os, re, argparse

FILE_ID = os.environ.get("HW_FILE_ID", "")
SHEET_ID = os.environ.get("HW_SHEET_ID", "")
TEST_FILE_ID = os.environ.get("HW_TEST_FILE_ID", "")   # 【测试】写通道预研表
NF = "串号查无此机·请核对"
# 未激活文案必须与 check_activation.MISSING_TEXT（按查询当日动态生成）一致。
# 旧版硬编码在跨天后会失效，故改为动态取源，编码器/JS 解码器共用同一常量，离线往返断言兜底。
try:
    import check_activation as _C
    UNACT = _C.MISSING_TEXT
except Exception:
    import datetime as _dt
    _t = _dt.date.today()
    UNACT = "截止%d/%d/%d日未激活" % (_t.year, _t.month, _t.day)
MOD = 1000000007
B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def b36(n: int) -> str:
    if n == 0:
        return "0"
    s = ""
    while n:
        s = B36[n % 36] + s
        n //= 36
    return s


def encode_token(v: str) -> str:
    if v == UNACT:
        return "UUUU"
    if v == NF:
        return "NNNN"
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", v)
    if not m:
        raise ValueError("无法编码的非日期值: %r" % v)
    y, mo, d = map(int, m.groups())
    code = (y - 2000) * 10000 + mo * 100 + d
    t = b36(code).rjust(4, "0")
    assert len(t) == 4 and re.fullmatch(r"[0-9a-z]{4}", t), t
    assert t not in ("UUUU", "NNNN"), t
    return t


def decode_token(t: str) -> str:
    """与 JS 解码器逐行镜像，仅用于离线往返断言。"""
    if t == "UUUU":
        return UNACT
    if t == "NNNN":
        return NF
    c = int(t, 36)
    y = 2000 + c // 10000
    rem = c % 10000
    mo = rem // 100
    d = rem % 100
    return "%d/%d/%d" % (y, mo, d)


def checksum(vals) -> int:
    s = 0
    for v in vals:
        for ch in v:
            s = (s + ord(ch)) % MOD
    return s


def build_js(start0: int, tokens, n: int, exp_sum: int) -> str:
    S = "".join(tokens)
    # 把超长令牌串切成 ≤160 字符的短字面量再用 + 拼接，降低手抄超长重复
    # base36 串时的增删漂移。JS 端仍对完整 S 做 count+checksum，不符绝不落表。
    SEG = 160
    parts = [S[i:i + SEG] for i in range(0, len(S), SEG)]
    s_expr = "+".join("'" + p + "'" for p in parts)
    js = (
        "var ss=SpreadsheetApp.getActiveSpreadsheet();"
        "var sh=ss.getSheetById('" + SHEET_ID + "')||ss.getActiveSheet();"
        "var S=" + s_expr + ";var START=" + str(start0) + ";var N=" + str(n)
        + ";var EXP=" + str(exp_sum) + ";"
        "var vals=[];var sum=0;var i,t,v,k,c,y,rem,mo,d,cur,need;"
        "for(i=0;i<S.length;i+=4){t=S.substr(i,4);"
        "if(t==='UUUU'){v='" + UNACT + "';}"
        "else if(t==='NNNN'){v='" + NF + "';}"
        "else{c=parseInt(t,36);y=2000+Math.floor(c/10000);rem=c%10000;"
        "mo=Math.floor(rem/100);d=rem%100;v=y+'/'+mo+'/'+d;}"
        "vals.push([v]);"
        "for(k=0;k<v.length;k++){sum=(sum+v.charCodeAt(k))%" + str(MOD) + ";}}"
        "if(vals.length!==N){console.log('OP_CHUNK_RESULT ok=false reason=count got='+vals.length+' want='+N);}"
        "else if(sum!==EXP){console.log('OP_CHUNK_RESULT ok=false reason=checksum got='+sum+' want='+EXP);}"
        "else{need=START+N;cur=sh.getLastRow();if(cur<need){try{sh.insertRows(cur+1,need-cur);}catch(e){}}"
        "var rng=sh.getRange(START+1,2,N,1);rng.setNumberFormat('@');rng.setValues(vals);"
        "console.log('OP_CHUNK_RESULT ok=true start='+START+' n='+N+' first='+vals[0][0]+' last='+vals[N-1][0]+' sum='+sum);}"
    )
    assert '"' not in js, "js_script 含双引号，违反零转义约定"
    assert "\n" not in js, "js_script 应为单行"
    return js


def write_params(path, file_id, js):
    params = {"file_id": file_id, "sheet_id": SHEET_ID, "js_script": js}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(params, f, ensure_ascii=False, separators=(",", ":"))
    # 重新解析确认是合法 JSON
    json.load(open(path, encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--payload", default="write_payload.json")
    ap.add_argument("--dir", default="cc_chunks")
    ap.add_argument("--size", type=int, default=600)
    args = ap.parse_args()

    cells = json.load(open(args.payload, encoding="utf-8"))
    if isinstance(cells, dict):
        cells = cells.get("changed_values") or cells.get("values") or cells.get("payload")
    cells = sorted(cells, key=lambda c: c["row"])
    rows = [c["row"] for c in cells]
    assert rows == list(range(rows[0], rows[0] + len(rows))), "payload 行不连续"
    vals = [c["string_value"] for c in cells]

    # 全量离线往返 + 分类统计
    tokens_all = [encode_token(v) for v in vals]
    back = [decode_token(t) for t in tokens_all]
    assert back == vals, "离线编解码往返不一致"
    n_unact = sum(v == UNACT for v in vals)
    n_nf = sum(v == NF for v in vals)
    n_date = len(vals) - n_unact - n_nf
    print("ROUNDTRIP_OK total=%d unact=%d notfound=%d date=%d" %
          (len(vals), n_unact, n_nf, n_date))

    os.makedirs(args.dir, exist_ok=True)
    for fn in os.listdir(args.dir):
        if fn.startswith("cc_") and fn.endswith(".json"):
            os.remove(os.path.join(args.dir, fn))

    manifest = {"file_id": FILE_ID, "sheet_id": SHEET_ID, "size": args.size,
                "total": len(cells), "chunks": []}
    idx = 0
    for i in range(0, len(cells), args.size):
        part = cells[i:i + args.size]
        start0 = part[0]["row"]
        pv = [c["string_value"] for c in part]
        toks = [encode_token(v) for v in pv]
        assert [decode_token(t) for t in toks] == pv
        exp = checksum(pv)
        js = build_js(start0, toks, len(pv), exp)
        fn = os.path.join(args.dir, "cc_%03d.json" % idx)
        write_params(fn, FILE_ID, js)
        manifest["chunks"].append({
            "idx": idx, "rmin": start0, "rmax": start0 + len(part) - 1,
            "count": len(part), "bytes": os.path.getsize(fn),
            "first": pv[0], "last": pv[-1], "sum": exp, "file": fn,
        })
        idx += 1

    # 测试表专用块：与 cc_000 同 js（前 size 行），仅 file_id 换成测试表
    first = manifest["chunks"][0]
    test_js = json.load(open(first["file"], encoding="utf-8"))["js_script"]
    test_path = os.path.join(args.dir, "test_000.json")
    write_params(test_path, TEST_FILE_ID, test_js)

    with open(os.path.join(args.dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    print("GEN_OK chunks=%d size=%d dir=%s" % (idx, args.size, args.dir))
    for c in manifest["chunks"]:
        print("cc_%03d rows %d..%d n=%d %dB sum=%d first=%r last=%r" %
              (c["idx"], c["rmin"], c["rmax"], c["count"], c["bytes"], c["sum"],
               c["first"][:16], c["last"][:16]))
    print("TEST_CHUNK", test_path, os.path.getsize(test_path), "B ->", TEST_FILE_ID)


if __name__ == "__main__":
    main()
