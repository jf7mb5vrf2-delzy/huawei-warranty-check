#!/usr/bin/env python3
"""payload -> 一次调用完成「A列未变校验 + 写B列 + 逐格回读校验」的最短 JS。

用法:
  python3 gen_compact.py <payload.json> [--input input.csv] [--dry]
   - payload: [{row,col,value_type,string_value},...] 或 {values|changed_values:[...]}
   - --input: 本批 input.csv（含表头「串号,保修日期」），用来生成 A 列指纹；
              不传则跳过 A 列校验（仅做 B 列成本预检 + 写后回读）
   - --dry:   只校验不写（可安全演练）
   - --chunk-rows N --chunk-dir DIR: 通道对大脚本打回时的分块模式。

设计要点：
 1. 只发一次 MCP：precheck -> 分段 setValues -> getValues 回读逐格比对，一次返回
    A 是否被改、写了多少行、哪几行不一致。
 2. A 列指纹 = 按【物理行号】加权的字符码累加和 % 1e9+7 + 首串 + 末串。
    - 加权用 row（数据行号 1-based），不用段内序号；串号取原样（不 strip）。
    - 任一不符即 stage='A_CHANGED' 且一行都不写。
 3. 空值项一律丢弃（写出空串会抹掉用户已有内容）。
 4. 值序列编码为【两位 base36 索引串】T，配合段起点 ST；抄错由 TCK 直接拦成 precheck_tck，零脏写。
 5. 四道闸：T 长度 -> TCK -> CK（值分布字符和）-> A 指纹。任一不符都不写。
"""
import argparse
import csv
import json
import sys

M = 1000000007
CH = "0123456789abcdefghijklmnopqrstuvwxyz"
# 索引编码：两位 base36（00..zz，共 36²=1296 种），突破旧单字符 36 种上限。
IDX_BASE = len(CH)
IDX_MAX = IDX_BASE * IDX_BASE


def enc_idx(i):
    """值子集下标 -> 两位 base36 令牌（前导零补齐，0->'00'）。"""
    return CH[i // IDX_BASE] + CH[i % IDX_BASE]


def load_payload(path):
    d = json.load(open(path, encoding="utf-8"))
    if isinstance(d, dict):
        d = d.get("values") or d.get("changed_values") or []
    return [v for v in d if str(v.get("string_value", "")) != ""]


def load_serials(path, raw=False):
    """读 A 列串号。raw=False：strip 后返回；raw=True：原样返回（用于 A 列指纹）。"""
    rows = list(csv.reader(open(path, encoding="utf-8")))
    out = []
    for i, r in enumerate(rows):
        if i == 0:
            continue
        sn = r[0] if r else ""
        if sn.strip():
            out.append(sn if raw else sn.strip())
    return out


def build(vals, serials=None, dry=False, mode="all"):
    V, idx = [], []
    for v in vals:
        val = v["string_value"]
        if val not in V:
            V.append(val)
        idx.append(V.index(val))
    assert len(V) <= IDX_MAX, "值种类超过 %d" % IDX_MAX

    pairs = sorted((v["row"], i) for v, i in zip(vals, idx))
    rows = [p[0] for p in pairs]

    # 段表：扁平 [start,count,start,count,...]，按行连续切段。
    segs = []
    for r in rows:
        if segs and r == segs[-1][0] + segs[-1][1]:
            segs[-1][1] += 1
        else:
            segs.append([r, 1])
    ST = [x for sg in segs for x in sg]
    RB = rows[-1]

    T = "".join(enc_idx(i) for i in idx)
    ck = sum(sum(ord(c) for c in v["string_value"]) for v in vals) % M
    tck = sum(ord(c) for c in T) % M

    ack, af, al = None, "", ""
    if serials:
        n = min(len(serials), len(pairs))
        if len(serials) != len(pairs):
            sys.stderr.write(
                "WARN serials=%d rows=%d 条数不等，按前 %d 条算指纹\n"
                % (len(serials), len(pairs), n)
            )
        ack = sum(sum(ord(c) for c in serials[i]) * pairs[i][0] for i in range(n)) % M
        af, al = serials[0], serials[-1]
    else:
        n = 0

    sub = {
        "@V@": json.dumps(V, ensure_ascii=True).replace('"', "'"),
        "@T@": T,
        "@ST@": "[" + ",".join(str(x) for x in ST) + "]",
        "@RB@": str(RB),
        "@N@": str(len(vals)),
        "@CK@": str(ck),
        "@TCK@": str(tck),
        "@ACNT@": str(n),
        "@ACK@": "null" if ack is None else str(ack),
        "@ACF@": af,
        "@ACL@": al,
        "@DRY@": "true" if dry else "false",
    }

    HEAD = (
        "const V=@V@;const T='@T@';const ST=@ST@;const RB=@RB@,N=@N@;"
        "const CK=@CK@,TCK=@TCK@,ACNT=@ACNT@,ACK=@ACK@,ACF='@ACF@',ACL='@ACL@';const DRY=@DRY@;"
        "const Mv=1000000007;const R={};try{const ss=SpreadsheetApp.getActiveSpreadsheet();"
        "const sh=ss.getSheetById('')||ss.getActiveSheet();"
        "let tck=0;for(let i=0;i<T.length;i++)tck+=T.charCodeAt(i);tck=tck%Mv;"
        "let ck=0,vn=[];for(let i=0;i<T.length;i+=2){const v=V[parseInt(T.substr(i,2),36)];vn.push(v);"
        "for(let q=0;q<v.length;q++)ck+=v.charCodeAt(q);}ck=ck%Mv;R.cnt=vn.length;R.ck=ck;R.tck=tck;"
    )
    CHK = (
        "let st='';if(T.length!==N*2||tck!==TCK){st='precheck_tck';}else if(ck!==CK){st='precheck_ck';}"
        "else if(ACNT>0){const av=sh.getRange(2,1,RB,1).getValues();let a=0,an=0;"
        "for(let k=0;k<ST.length;k+=2){const s0=ST[k],m=ST[k+1];"
        "for(let j=0;j<m;j++){const ro=s0+j;const s=String(av[ro-1][0]);let t=0;"
        "for(let q=0;q<s.length;q++)t+=s.charCodeAt(q);a+=t*ro;an++;}}"
        "a=a%Mv;R.ack=a;"
        "if(an!==ACNT||a!==ACK||String(av[ST[0]-1][0])!==ACF||String(av[RB-1][0])!==ACL){st='A_CHANGED';}}"
    )
    CHKW = (
        "let st='';if(T.length!==N*2||tck!==TCK){st='precheck_tck';}else if(ck!==CK){st='precheck_ck';}"
        "else if(ACNT>0&&(String(sh.getRange(ST[0]+1,1,1,1).getValue())!==ACF"
        "||String(sh.getRange(ST[ST.length-2]+ST[ST.length-1],1,1,1).getValue())!==ACL)){st='A_CHANGED';}"
    )
    BODY = (
        "if(!DRY){let p=0;for(let k=0;k<ST.length;k+=2){const s0=ST[k],m=ST[k+1];"
        "const out=[];for(let j=0;j<m;j++){out.push([vn[p]]);p++;}"
        "const rg=sh.getRange(s0+1,2,m,1);rg.setNumberFormat('@');rg.setValues(out);}}"
        "const bad=[];let p=0;for(let k=0;k<ST.length;k+=2){const s0=ST[k],m=ST[k+1];"
        "const bv=sh.getRange(s0+1,2,m,1).getValues();"
        "for(let j=0;j<m;j++){const ro=s0+j;if(String(bv[j][0])!==vn[p])bad.push(ro);p++;}}"
        "R.bad=bad.length;R.badrows=bad.slice(0,8);R.ok=(bad.length===0);R.dry=DRY;"
    )
    TAIL = (
        "}catch(e){if(R.ok===undefined){R.ok=false;R.err=String(e&&(e.stack||e.message)||e);}}"
        "console.log('OP_CHUNK_RESULT '+JSON.stringify(R));"
    )

    if mode == "precheck":
        js = HEAD + CHK + "R.stage=st;R.ok=(st==='');" + TAIL
    elif mode == "write":
        js = HEAD + CHKW + "R.stage=st;if(st!==''){R.ok=false;}else{" + BODY + "}" + TAIL
    else:  # all
        js = HEAD + CHK + "R.stage=st;if(st!==''){R.ok=false;}else{" + BODY + "}" + TAIL

    for k, v in sub.items():
        js = js.replace(k, v)
    return js, len(vals), len(V), len(segs), ck, tck, ack, (rows[0], RB)


def build_ack_js(segs, rb, acnt, ack, acf, acl):
    """独立的 A 列指纹只读预检（不依赖 V/T，体积小）。写表前先发它，真机 ok=true 才允许写。"""
    st = "[" + ",".join(str(x) for sg in segs for x in sg) + "]"
    tpl = (
        "const ST=@ST@,RB=@RB@,ACNT=@ACNT@,ACK=@ACK@,ACF='@ACF@',ACL='@ACL@';"
        "const Mv=@M@;const R={};try{const sh=SpreadsheetApp.getActiveSpreadsheet().getSheetById('');"
        "const av=sh.getRange(2,1,RB,1).getValues();let a=0,an=0;"
        "for(let k=0;k<ST.length;k+=2){const s0=ST[k],m=ST[k+1];"
        "for(let j=0;j<m;j++){const ro=s0+j;const s=String(av[ro-1][0]);let t=0;"
        "for(let q=0;q<s.length;q++)t+=s.charCodeAt(q);a+=t*ro;an++;}}"
        "a=a%Mv;R.ack=a;R.an=an;R.f=String(av[ST[0]-1][0]);R.l=String(av[RB-1][0]);"
        "R.ok=(an===ACNT&&a===ACK&&R.f===ACF&&R.l===ACL);"
        "}catch(e){R.ok=false;R.err=String(e&&(e.stack||e.message)||e);}"
        "console.log('ACKTEST '+JSON.stringify(R));"
    )
    return (tpl.replace("@ST@", st).replace("@RB@", str(rb))
            .replace("@ACNT@", str(acnt)).replace("@ACK@", str(ack))
            .replace("@ACF@", acf).replace("@ACL@", acl).replace("@M@", str(M)))


def build_chunk_js(part, dry=False):
    """单个物理连续块的写入+块内回读脚本。part=[(row,value),...] 按 row 升序且连续。"""
    bv = []
    for _r, v in part:
        if v not in bv:
            bv.append(v)
    assert len(bv) <= IDX_MAX, "单块值种类超过 %d" % IDX_MAX
    t = "".join(enc_idx(bv.index(v)) for _r, v in part)
    tck = sum(ord(c) for c in t) % M
    s0, m = part[0][0], len(part)
    vjs = json.dumps(bv, ensure_ascii=True).replace('"', "'")
    tpl = (
        "const V=@V@;const T='@T@';const TCK=@TCK@;const S0=@S0@,M=@M@;const DRY=@DRY@;"
        "const Mv=@MOD@;const R={};try{const sh=SpreadsheetApp.getActiveSpreadsheet().getSheetById('');"
        "let tck=0;for(let i=0;i<T.length;i++)tck+=T.charCodeAt(i);tck=tck%Mv;"
        "if(T.length!==M*2||tck!==TCK){R.stage='CHUNK_TCK';R.ok=false;}"
        "else{const vn=[];for(let i=0;i<T.length;i+=2)vn.push(V[parseInt(T.substr(i,2),36)]);"
        "if(!DRY){const out=[];for(let j=0;j<M;j++)out.push([vn[j]]);"
        "const rg=sh.getRange(S0+1,2,M,1);rg.setNumberFormat('@');rg.setValues(out);}"
        "const bv2=sh.getRange(S0+1,2,M,1).getValues();let bad=[];"
        "for(let j=0;j<M;j++){if(String(bv2[j][0])!==vn[j])bad.push(S0+j);}"
        "R.s0=S0;R.m=M;R.bad=bad.length;R.badrows=bad.slice(0,8);R.dry=DRY;R.ok=(bad.length===0);}"
        "}catch(e){R.ok=false;R.err=String(e&&(e.stack||e.message)||e);}"
        "console.log('FILL '+JSON.stringify(R));"
    )
    js = (tpl.replace("@V@", vjs).replace("@T@", t).replace("@TCK@", str(tck))
          .replace("@S0@", str(s0)).replace("@M@", str(m))
          .replace("@DRY@", "true" if dry else "false").replace("@MOD@", str(M)))
    return js, tck


def write_chunks(vals, serials, chunk_rows, chunk_dir, dry=False):
    """按物理连续段切小块（绝不跨洞），输出 ack.js + fill_XX.js 到 chunk_dir。"""
    import os
    os.makedirs(chunk_dir, exist_ok=True)
    pairs = sorted((v["row"], v["string_value"]) for v in vals)
    rows = [p[0] for p in pairs]

    segs = []
    for r in rows:
        if segs and r == segs[-1][0] + segs[-1][1]:
            segs[-1][1] += 1
        else:
            segs.append([r, 1])
    rb = rows[-1]

    ack, acf, acl = None, "", ""
    if serials:
        n = min(len(serials), len(pairs))
        if len(serials) != len(pairs):
            sys.stderr.write(
                "WARN serials=%d rows=%d 条数不等，按前 %d 条算指纹\n"
                % (len(serials), len(pairs), n))
        ack = sum(sum(ord(c) for c in serials[i]) * pairs[i][0] for i in range(n)) % M
        acf, acl = serials[0], serials[-1]
        with open(os.path.join(chunk_dir, "ack.js"), "w", encoding="utf-8") as f:
            f.write(build_ack_js(segs, rb, len(pairs), ack, acf, acl))

    blocks, vi = [], 0
    for s0, count in segs:
        seg = pairs[vi:vi + count]
        vi += count
        for off in range(0, count, chunk_rows):
            blocks.append(seg[off:off + chunk_rows])

    manifest = []
    for i, part in enumerate(blocks, 1):
        js, tck = build_chunk_js(part, dry)
        fn = "fill_%02d.js" % i
        with open(os.path.join(chunk_dir, fn), "w", encoding="utf-8") as f:
            f.write(js)
        manifest.append((fn, part[0][0], len(part), len(js.encode("utf-8")), tck))
    return segs, rb, ack, manifest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("payload")
    ap.add_argument("--input")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--mode", choices=["all", "precheck", "write"], default="all",
                    help="all=一次调用校验+写+回读；precheck/write=拆两步降级路径")
    ap.add_argument("--chunk-rows", type=int, default=0,
                    help=">0 时分块输出到 --chunk-dir")
    ap.add_argument("--chunk-dir", default="/tmp/qa_run/chunks",
                    help="分块 JS 输出目录（中间文件，收尾随临时目录删除）")
    a = ap.parse_args()
    vals = load_payload(a.payload)
    if not vals:
        sys.exit(2)
    serials = load_serials(a.input, raw=True) if a.input else None

    if a.chunk_rows > 0:
        segs, rb, ack, manifest = write_chunks(
            vals, serials, a.chunk_rows, a.chunk_dir, a.dry)
        sys.stderr.write(
            "CHUNK_MODE rows=%d segs=%d chunks=%d chunk_rows=%d dir=%s dry=%s\n"
            % (len(vals), len(segs), len(manifest), a.chunk_rows, a.chunk_dir, a.dry))
        if ack is not None:
            sys.stderr.write("ACK 预检: %s/ack.js ack=%s（先发送，真机 ok=true 再写）\n"
                             % (a.chunk_dir, ack))
        for fn, s0, m, L, tck in manifest:
            warn = "  ⚠超1500B建议调小--chunk-rows" if L > 1500 else ""
            sys.stderr.write("  %s rows=%d-%d m=%d bytes=%d tck=%d%s\n"
                             % (fn, s0, s0 + m - 1, m, L, tck, warn))
        sys.stderr.write("顺序：①ack.js ②fill_01..%02d 串行发送 ③get_cell_data 回读本地逐格比对\n"
                         % len(manifest))
        return

    js, n, nv, ns, ck, tck, ack, rg = build(vals, serials, a.dry, a.mode)
    sys.stderr.write(
        "mode=%s rows=%d uniq=%d segs=%d ck=%d tck=%d ack=%s A列校验=%s 行范围=%d-%d len=%d\n"
        % (a.mode, n, nv, ns, ck, tck, "-" if ack is None else ack,
           "on" if serials else "off", rg[0], rg[1], len(js))
    )
    print(js)


if __name__ == "__main__":
    main()
