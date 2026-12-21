#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查激活：读腾讯文档 A 列 -> 内存批量查询 -> 回写 B 列。

单文件、纯 Python 标准库、零第三方依赖、不 import 任何本地模块。
全程不产生结果文件（无 CSV / 日志 / raw / __pycache__），结果只在腾讯文档看。
"""
import sys
sys.dont_write_bytecode = True

import csv
import datetime
import glob
import io
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("HW_PORT", "9333"))
PROFILE_DIR = os.path.join(HERE, ".hw_chrome_profile")
HOME = "https://consumer.huawei.com/cn/support/warranty-query/"
APP_ID = "96E6614BD648F3582A2D6D657C5CC768"
BASE = "https://sgw-cn.c.huawei.com/forward/ccpc/ccps"
API_RECORD = BASE + "/getDeviceRecordAt/1000"
API_WARRANTY = BASE + "/getDeviceAndWarrantyInfoAt/1000"
API_RIGHT_V20 = BASE + "/getDeviceRightV20/1000"   # 电子三包凭证权益（预估保修截止日期在此）
CODE_NOT_LOGIN = ("500003", "500004", "403")
# 网关/会话硬故障码：登录失效、限流、网络/JS 失败——只有这类才触发安全闸门中止。
HARD_CODES = ("500003", "500004", "403", "ERR", "-", "None")
# 5000=「设备信息不存在」：单条串号在华为系统查无此机（录入错误/非华为/未入库），
# 属业务结果而非网关故障，不触发整批中止；在 B 列单独标「查无此机」供人工核对。
CODE_NOT_FOUND = "5000"
NOTFOUND_TEXT = "串号查无此机·请核对"

# 腾讯文档定位：从环境变量读取，开源版不写死生产表 ID。
FILE_ID, SHEET_ID = os.environ.get("HW_FILE_ID", ""), os.environ.get("HW_SHEET_ID", "")
BATCH = 300
# 风控优先：并发 + 批次间隔；安全闸门（批次降级/逐条兜底/早停/最终15%拒写）一律不变。
BATCH_QUERY = int(os.environ.get("HW_CONCURRENCY", "24"))
BATCH_GAP = float(os.environ.get("HW_GAP", "0"))
# 自适应并发（AIMD）：成功时加性增 C_STEP，失败时乘性减半，钳在 [C_MIN, C_MAX]。
C_MIN = int(os.environ.get("HW_C_MIN", "10"))
C_MAX = int(os.environ.get("HW_C_MAX", "48"))
C_STEP = int(os.environ.get("HW_C_STEP", "4"))
_t = datetime.date.today()
MISSING_TEXT = "截止%d/%d/%d日未激活" % (_t.year, _t.month, _t.day)


# ---------------------------------------------------------------- WebSocket
class WS:
    """极简 WebSocket 客户端（够用于 CDP），不依赖 websocket-client。"""

    def __init__(self, url, timeout=120):
        hostport, _, path = url[5:].partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""
        import base64
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, hostport, key))
        self.sock.sendall(req.encode())
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("WebSocket 握手连接被关闭")
            self._buf += chunk
        head, _, self._buf = self._buf.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise IOError("WebSocket 握手失败：%s" % head[:200].decode("utf-8", "ignore"))

    def _read(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise IOError("WebSocket 连接已断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._frame(0x1, text.encode("utf-8"))

    def recv(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0x8:
                raise IOError("WebSocket 被对端关闭")
            if opcode in (0x1, 0x0):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self._frame(0x8, b"")
            self.sock.close()
        except Exception:
            pass


class Tab:
    def __init__(self, ws_url):
        self.ws = WS(ws_url)
        self._id = 0

    def call(self, method, params=None):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                return msg

    def js(self, expr, await_promise=True):
        r = self.call("Runtime.evaluate", {"expression": expr,
                                           "awaitPromise": await_promise,
                                           "returnByValue": True,
                                           "userGesture": True})
        res = r.get("result") or {}
        if res.get("exceptionDetails"):
            raise RuntimeError(json.dumps(res["exceptionDetails"], ensure_ascii=False)[:200])
        return (res.get("result") or {}).get("value")

    def close(self):
        self.ws.close()


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def cdp_get(path):
    # 本地调试端口必须绕过系统代理，否则可能被拦成 502
    with _OPENER.open("http://127.0.0.1:%d%s" % (PORT, path), timeout=10) as r:
        return json.loads(r.read().decode())


def fresh_tab():
    pages = [t for t in cdp_get("/json/list") if t.get("type") == "page"]
    if not pages:
        # 浏览器进程还在但标签页被关光了，自动新开一个查询页
        try:
            _OPENER.open(urllib.request.Request(
                "http://127.0.0.1:%d/json/new?%s" % (PORT, HOME), method="PUT"),
                timeout=10).read()
            time.sleep(2)
            pages = [t for t in cdp_get("/json/list") if t.get("type") == "page"]
        except Exception:
            pass
    if not pages:
        raise RuntimeError("没有可用的浏览器标签页")
    return Tab(pages[0]["webSocketDebuggerUrl"])


# ---------------------------------------------------------------- Browser
def find_browser():
    if os.environ.get("HW_BROWSER") and os.path.exists(os.environ["HW_BROWSER"]):
        return os.environ["HW_BROWSER"]
    s = platform.system()
    if s == "Darwin":
        cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    elif s == "Windows":
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
        cands = [os.path.join(r, p) for r in roots if r for p in (
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe")]
    else:
        cands = ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/microsoft-edge"]
        for name in ("google-chrome", "chromium", "chromium-browser"):
            p = shutil.which(name)
            if p:
                cands.insert(0, p)
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def clear_stale_locks():
    try:
        cdp_get("/json/version")
        return
    except Exception:
        pass
    locks = glob.glob(os.path.join(PROFILE_DIR, "Singleton*"))
    if not locks:
        return
    # SingletonLock/Socket 是符号链接，某些环境下 os.unlink 会被系统拒绝。用系统命令删。
    if platform.system() != "Windows":
        subprocess.run(["/bin/rm", "-f"] + locks,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for p in locks:
        try:
            os.unlink(p)
        except Exception:
            pass


def launch_browser():
    try:
        cdp_get("/json/version")
        return
    except Exception:
        pass
    clear_stale_locks()
    exe = find_browser()
    if not exe:
        sys.exit("没有找到 Chrome / Edge。请安装，或设 HW_BROWSER=/浏览器路径")
    args = [exe, "--remote-debugging-port=%d" % PORT,
            "--user-data-dir=%s" % PROFILE_DIR,
            "--no-first-run", "--no-default-browser-check",
            "--disable-popup-blocking",
            "--no-sandbox", "--disable-gpu", "--disable-crash-reporter",
            HOME]
    creation = 0
    if platform.system() == "Windows":
        creation = subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=creation)
    for _ in range(60):
        try:
            cdp_get("/json/version")
            return
        except Exception:
            time.sleep(0.5)
    sys.exit("浏览器调试端口启动失败（端口 %d 被占用？改 HW_PORT）" % PORT)


# ---------------------------------------------------------------- Query
def api_call(tab, url, body):
    expr = ("(async()=>{const r=await fetch(%s,{method:'POST',credentials:'include',"
            "headers:{'Content-Type':'application/json','SGW-APP-ID':%s},"
            "body:JSON.stringify(%s)});return await r.text()})()"
            % (json.dumps(url), json.dumps(APP_ID), json.dumps(body)))
    try:
        return json.loads(tab.js(expr))
    except Exception as e:
        return {"responseCode": "-", "responseDesc": str(e)[:120], "responseData": None}


def is_logged_in(tab):
    r = api_call(tab, API_RECORD, {"sn": "123456789012345", "langType": "zh",
                                   "countryCode": "cn", "langCode": "zh",
                                   "siteCode": "cn", "channelCode": "0"})
    code = str(r.get("responseCode") or "").strip()
    # 网络/JS 层失败 api_call 兜底成 "-"/"ERR"。这是“未知”而非已登录：必须返回 False。
    if code in ("", "-", "ERR", "None"):
        return False, r
    return code not in CODE_NOT_LOGIN, r


def reload_and_recheck(tab):
    """页面显示已登录但网关会话过期时，重载一次即可同步（实测有效）。"""
    try:
        tab.call("Page.navigate", {"url": HOME})
        time.sleep(5)
        return fresh_tab()
    except Exception:
        return tab


def gateway_ready(tab, sns, tries=12):
    """探活 SGW 网关：真实串号里绝大多数返回 200 且有数据，即网关已同步。
    防「半登录」——站点登录态通过，但 sgw 网关未同步时设备查询全返 5000/null，
    会把真已激活设备也误判成未激活。要求 majority(>=80%) 返回 200。"""
    probe = [s.strip().strip("'\"" ) for s in sns[:8] if s]
    if not probe:
        return True
    for _ in range(tries):
        try:
            recs = query_batch(tab, probe)
            codes = [str(r.get("code")) for r in recs.values()]
            if codes and sum(c == "200" for c in codes) >= len(codes) * 0.8:
                return True
        except Exception:
            pass
        time.sleep(4)
    return False


def wait_login(tab):
    doc_sn = [a for _, a, _ in read_doc() if a]

    def sso_click():
        expr = ("(()=>{const el=Array.from(document.querySelectorAll('span,a,div,button'))"
                ".find(e=>{const t=(e.textContent||'').trim();"
                "return /^登\\s*录/.test(t)&&t.length<=12});"
                "if(!el)return false;el.click();return true})()")
        try:
            return tab.js(expr, await_promise=False)
        except Exception:
            return False

    # 1) 站点登录态：is_logged_in 用假串号，5000 即视为已登录
    ok, _ = is_logged_in(tab)
    if not ok:
        tab = reload_and_recheck(tab)
        ok, _ = is_logged_in(tab)
    if not ok:
        sso_click()
        time.sleep(6)
        tab = ensure_page(tab, force=True)
        wait_page_ready(tab)
        ok, _ = is_logged_in(tab)
    # 2) SGW 网关探活（半登录/未同步时设备查询全返 5000/null）
    if ok and not gateway_ready(tab, doc_sn):
        sso_click()
        time.sleep(6)
        tab = ensure_page(tab, force=True)
        wait_page_ready(tab)
        ok = gateway_ready(tab, doc_sn)
    # 3) 仍不行 → 人工登录兜底：直接弹二维码页，最多等 90 秒，超时立刻失败
    if not ok:
        login_url = ("https://id1.cloud.huawei.com/CAS/portal/loginAuth.html"
                     "?reqClientType=27&loginChannel=27000000&regionCode=cn"
                     "&lang=zh-cn&themeName=red&clientID=103843725"
                     "&service=https%3A%2F%2Fconsumer.huawei.com%2Fcn%2Fsupport%2Fwarranty-query%2F")
        try:
            tab.call("Page.navigate", {"url": login_url})
            time.sleep(4)
        except Exception:
            pass
        if platform.system() == "Darwin":
            subprocess.run(["osascript", "-e",
                            'tell application "Google Chrome" to activate'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("=" * 54)
        print("  ⚠ 华为账号登录态已过期，需扫码")
        print("  已弹出登录页二维码，请手机扫码")
        print("  最多等 90 秒，超时立即退出（B 列不会改动）")
        print("=" * 54 + "\n", flush=True)
        waited = 0
        while True:
            time.sleep(3)
            waited += 3
            try:
                # 扫码回调 URL 带 ticket 时，重载 HOME 消费 ticket 同步会话
                url = tab.js("location.href", await_promise=False) or ""
                if "ticket=" in url:
                    tab.call("Page.navigate", {"url": HOME})
                    time.sleep(5)
                    tab = fresh_tab()
                    wait_page_ready(tab)
                if is_logged_in(tab)[0]:
                    ok = True
                    print("  登录已恢复，继续查询\n", flush=True)
                    break
            except Exception:
                try:
                    tab = fresh_tab()
                except Exception:
                    pass
            if waited % 15 == 0:
                print("  …等待扫码 %d/90 秒" % waited, flush=True)
            if waited >= 90:
                sys.exit("⚠ 华为账号未登录（等扫码 90 秒超时）。B 列未改动。请扫码后重跑「查激活」。")
    return tab


def query_one(tab, sn):
    rec = api_call(tab, API_RECORD, {"sn": sn, "langType": "zh", "countryCode": "cn",
                                     "langCode": "zh", "siteCode": "cn", "channelCode": "0"})
    dev = ((rec.get("responseData") or {}).get("deviceRecord") or {})
    card = dev.get("electronicCardDate") or ""
    activated = "Y" if card else "N"
    end = ""
    if activated == "Y":
        w = api_call(tab, API_WARRANTY, {
            "sn": sn, "countryCode": "cn", "langCode": "zh", "language": "zh_CN",
            "country": "CN", "siteCode": "cn", "langType": "zh", "channelCode": "0",
            "needShowCarePlusFlag": "Y"})
        end = (((w.get("responseData") or {}).get("device") or {}).get("warrEndDate") or "").strip()
    return {"activated": activated, "warranty_end": end,
            "code": rec.get("responseCode"), "model": dev.get("offeringName", "")}


def wait_page_ready(tab, timeout=8):
    """等页面加载完再发 fetch，替代固定 sleep。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if tab.js("document.readyState", await_promise=False) == "complete":
                return
        except Exception:
            pass
        time.sleep(0.2)


def ensure_page(tab, force=False):
    """确保当前标签在 consumer.huawei.com 查询页。
    登录跳转常把页面留在 oauth-login 中间页，此时批量请求会全返 500003。"""
    try:
        url = tab.js("location.href", await_promise=False) or ""
    except Exception:
        url = ""
    if not force and "consumer.huawei.com/cn/support/warranty-query" in url:
        return tab
    try:
        tab.call("Page.navigate", {"url": HOME})
    except Exception:
        pass
    time.sleep(5)
    tab = fresh_tab()
    wait_page_ready(tab)
    return tab


def batch_fetch(tab, url, bodies):
    """一次 CDP 调用，在页面内用 Promise.all 并发请求一批，返回 [(key, resp), ...]。"""
    expr = """(async()=>{
      const url=%s, appId=%s, bodies=%s;
      const out = await Promise.all(bodies.map(async b => {
        try {
          const r = await fetch(url, {method:'POST', credentials:'include',
            headers:{'Content-Type':'application/json','SGW-APP-ID':appId},
            body: JSON.stringify(b.body)});
          return [b.key, await r.text()];
        } catch(e) { return [b.key, JSON.stringify({responseCode:'ERR',responseDesc:String(e)})]; }
      }));
      return JSON.stringify(out);
    })()""" % (json.dumps(url), json.dumps(APP_ID), json.dumps(bodies))
    pairs = json.loads(tab.js(expr))
    out = []
    for key, raw in pairs:
        try:
            out.append((key, json.loads(raw)))
        except Exception:
            out.append((key, {"responseCode": "ERR", "responseDesc": str(raw)[:120]}))
    return out


def record_body(sn):
    return {"sn": sn, "langType": "zh", "countryCode": "cn", "langCode": "zh",
            "siteCode": "cn", "channelCode": "0"}


def warranty_body(sn):
    return {"sn": sn, "countryCode": "cn", "langCode": "zh", "language": "zh_CN",
            "country": "CN", "siteCode": "cn", "langType": "zh", "channelCode": "0",
            "needShowCarePlusFlag": "Y"}


def right_body(sn):
    """页面真实参数（大写国家码），getDeviceRightV20 必须用这套才返回完整权益。"""
    return {"sn": sn, "langType": "zh-cn", "channelCode": "WEBSITE",
            "countryCode": "CN", "langCode": "zh-cn", "country": "CN",
            "language": "zh-cn", "siteCode": "zh_CN"}


def right_card(resp):
    """从 V20 权益里取电子三包凭证 BS03 的 (endDate, activated)。
    - endDate = 页面显示的预估保修截止日期（未激活设备也有个默认截止日，不能单凭它判激活）。
    - activated：warrStatus=='W' 且 sceneText 为空 才算真激活；
      未激活设备是 warrStatus='OOW' / descSelfTypeCode='BS03-01' / sceneText='未查询到…'。
    不用 warranty.warEndDate——那是含延保的截止，比页面值多 1 年。"""
    rights = ((resp or {}).get("responseData") or {}).get("right") or []
    for r in rights:
        if "电子三包" not in str(r.get("displayName", "")):
            continue
        for info in (r.get("privilegeInfoList") or []):
            if info.get("serviceCatCode") != "BS03":
                continue
            end = (info.get("endDate") or "").strip()
            scene = (info.get("sceneText") or "").strip()
            activated = (str(info.get("warrStatus") or "").upper() == "W"
                         and not scene
                         and str(info.get("descSelfTypeCode") or "").upper() == "BS03")
            return end, activated
    return "", False


def query_batch(tab, sns):
    """批量判激活；已激活的再并发取保修截止日。返回 {sn: row}。
    row 额外带 notfound（record=5000 且 V20 无任何电子三包权益=华为查无此机）与 v20_code。"""
    recs = dict(batch_fetch(tab, API_RECORD,
                            [{"key": s, "body": record_body(s)} for s in sns]))
    # 整批异常（限流/登录失效）时抛给 main 降级为逐条串行，避免整批误判未激活
    codes = [str(v.get("responseCode")) for v in recs.values()]
    bad = [c for c in codes if c not in ("200", "5000")]
    if bad:   # 任一硬故障码即整批降级，宁可慢也不误判
        raise RuntimeError("批量返回异常：%s" % ",".join(bad[:3]))
    rows, active = {}, []
    for sn in sns:
        rec = recs.get(sn, {})
        dev = ((rec.get("responseData") or {}).get("deviceRecord") or {})
        card = dev.get("electronicCardDate") or ""
        rows[sn] = {"activated": "Y" if card else "N", "warranty_end": "",
                    "code": rec.get("responseCode"), "model": dev.get("offeringName", ""),
                    "v20_code": "", "notfound": False}
        if card:
            active.append(sn)
    # 对全部串号取 V20 权益：判激活(耳机类 card=null 靠此) + 取电子三包凭证预估保修截止日期
    rs = dict(batch_fetch(tab, API_RIGHT_V20,
                          [{"key": s, "body": right_body(s)} for s in sns]))
    for sn in sns:
        rec_code = str((recs.get(sn) or {}).get("responseCode") or "")
        v20_resp = rs.get(sn) or {}
        rows[sn]["v20_code"] = str(v20_resp.get("responseCode") or "")
        end, v20_act = right_card(v20_resp)
        # 批量偶发漏返：V20 无结果时单条重试一次；record 已明确 5000 查无此机则不重复重试
        if not end and not v20_act and rec_code != CODE_NOT_FOUND:
            v20_resp = api_call(tab, API_RIGHT_V20, right_body(sn))
            rows[sn]["v20_code"] = str(v20_resp.get("responseCode") or "")
            end, v20_act = right_card(v20_resp)
        # 激活判定：电子卡日期(card) 或 V20 电子三包凭证确认激活(warrStatus=W 且无未查询到提示)
        if rows[sn]["activated"] != "Y" and v20_act:
            rows[sn]["activated"] = "Y"
        rows[sn]["warranty_end"] = end if rows[sn]["activated"] == "Y" else ""
        # 查无此机：record 明确 5000（设备信息不存在）且 V20 无任何 BS03 权益。
        # 未激活真机 V20 也有 BS03-01 + 默认截止日(end 非空)，不会落到这里。
        rows[sn]["notfound"] = (rec_code == CODE_NOT_FOUND and not end and not v20_act)
    return rows


# ---------------------------------------------------------------- Tencent Docs
def find_td_skill():
    # 交接包优先：同目录自带 tencentdocs.py（豆包云电脑无 WorkBuddy 插件时用）
    if os.path.isfile(os.path.join(HERE, "tencentdocs.py")):
        return HERE
    pats = [
        os.path.expanduser("~/.workbuddy/plugins/cache/workbuddy-builtin/tencent-docs-plugin/*/skills/tencent-docs"),
        os.path.expanduser("~/.workbuddy/plugins/cache/*/tencent-docs-plugin/*/skills/tencent-docs"),
    ]
    for pat in pats:
        for h in sorted(glob.glob(pat), reverse=True):
            if os.path.isfile(os.path.join(h, "tencentdocs.py")):
                return h
    sys.exit("找不到腾讯文档插件 tencentdocs.py：本目录应自带，或装 WorkBuddy 连接腾讯文档")


SKILL = None


def td(tool, args):
    global SKILL
    if SKILL is None:
        SKILL = find_td_skill()
    p = subprocess.run([sys.executable, "tencentdocs.py", "tdoc_call", "sheet-mcp", tool,
                        json.dumps(args, ensure_ascii=False)],
                       cwd=SKILL, capture_output=True, text=True)
    out = (p.stdout or "") + (p.stderr or "")
    if "no_token" in out:
        sys.exit("腾讯文档票据失效。请在 WorkBuddy 对话里重新发一句「查激活」刷新会话凭据。")
    try:
        return json.loads(out)
    except Exception:
        raise RuntimeError("腾讯文档调用失败：%s" % out[:400])


def read_doc():
    """返回 (row0, A值, B值)。row0 是 0-based：表头=0，屏幕第2行=1。
    保留 A 空但 B 有值的行，便于清理历史残留。"""
    d = td("get_cell_data", {"file_id": FILE_ID, "sheet_id": SHEET_ID,
                             "start_row": 0, "start_col": 0,
                             "end_row": 5000, "end_col": 1, "return_csv": True})
    o = json.loads(d["result"]["content"][0]["text"])
    rows = list(csv.reader(io.StringIO(o.get("csv_data", ""))))
    items = []
    for row0, r in enumerate(rows[1:], start=1):
        # 去引号：A 列串号常带表格「文本格式」前导单引号(')，不去掉会被 API 当成
        # 不同串号 → 全部返回「设备信息不存在」(5000)，整列误判未激活。
        a = r[0].strip().strip("'\"" ) if len(r) > 0 else ""
        b = r[1].strip() if len(r) > 1 else ""
        if a or b:
            items.append((row0, a, b))
    return items


def write_back(values):
    for i in range(0, len(values), BATCH):
        chunk = values[i:i + BATCH]
        r = td("set_range_value", {"file_id": FILE_ID, "sheet_id": SHEET_ID,
                                   "values": chunk})
        first, last = chunk[0]["row"] + 1, chunk[-1]["row"] + 1
        if '"error"' in json.dumps(r, ensure_ascii=False):
            sys.exit("写入 %d-%d 行失败：%s" % (first, last, str(r)[:300]))
        print("回写屏幕第 %d-%d 行 OK" % (first, last))


# ---------------------------------------------------------------- main
def main():
    items = read_doc()
    pairs = [(r0, a, b) for r0, a, b in items if a]
    if not pairs:
        sys.exit("腾讯文档 A 列为空")
    print("腾讯文档 A 列：%d 条\n" % len(pairs))

    launch_browser()
    tab = fresh_tab()
    wait_page_ready(tab)
    tab = ensure_page(tab)          # 别停在 OAuth 中间页
    tab = wait_login(tab)
    wait_page_ready(tab)

    # 分批并发查询；单批失败自动降级为逐条串行
    results, t0 = {}, time.time()
    unique_sns = list(dict.fromkeys(sn for _, sn, _ in pairs))  # 重复串号只查一次
    total = len(unique_sns)
    skip_note = "（去重后 %d 条）" % total if total < len(pairs) else ""
    gap = BATCH_GAP
    cur = max(C_MIN, min(C_MAX, BATCH_QUERY))
    n_total = n_hard = n_notfound = 0
    print("限速模式：起始并发 %d（自适应 %d-%d，步长 %d），批间隔基线 %.2fs\n"
          % (cur, C_MIN, C_MAX, C_STEP, gap))

    def _is_hard(code):
        return str(code or "") in HARD_CODES

    def _batch_hard(got):
        return sum(1 for r in got.values() if _is_hard(r.get("code")))

    def _batch_nf(got):
        return sum(1 for r in got.values() if r.get("notfound"))

    start = 0
    while start < total:
        cur = max(C_MIN, min(C_MAX, cur))
        sns = unique_sns[start:start + cur]
        got = None
        try:
            got = query_batch(tab, sns)
        except Exception as e:
            msg = str(e)
            # 会话/连接类故障：先重建查询页整批重试，别直接逐条降级
            if "500003" in msg or "Broken pipe" in msg or "Connection" in msg:
                print("  第 %d 批会话异常(%s)，重建页面后重试" %
                      (start // BATCH_QUERY + 1, msg[:40]), flush=True)
                try:
                    tab = ensure_page(tab, force=True)
                    got = query_batch(tab, sns)
                except Exception:
                    got = None
        # 整批大面积失败防护：硬故障(登录/网关/网络)或整批查无此机占比>80%，
        # 先重建页面重试一次；仍如此则中止，避免网关降级时把整列误判成未激活。
        # 注意：分散的单条 5000 查无此机(约4-5%)属正常业务结果，不触发。
        if got is not None:
            hard_n, nf_n = _batch_hard(got), _batch_nf(got)
            if hard_n + nf_n > len(got) * 0.8:
                print("  第 %d 批大面积异常(硬故障%d/查无此机%d/%d)，重建页面重试" %
                      (start // BATCH_QUERY + 1, hard_n, nf_n, len(got)), flush=True)
                try:
                    tab = ensure_page(tab, force=True)
                    got = query_batch(tab, sns)
                    hard_n, nf_n = _batch_hard(got), _batch_nf(got)
                    if hard_n + nf_n > len(got) * 0.8:
                        sys.exit("⚠ 第 %d 批重建后仍大面积异常(硬故障%d/查无此机%d/%d)，"
                                 "疑似网关降级或整批串号无效，已中止回写，B 列未被改动。"
                                 % (start // BATCH_QUERY + 1, hard_n, nf_n, len(got)))
                except SystemExit:
                    raise
                except Exception:
                    got = None
        if got is not None:
            results.update(got)
            n_total += len(got)
            n_hard += _batch_hard(got)
            n_notfound += _batch_nf(got)
            if gap > 0:                          # 成功即撤回退避，向基线收敛
                gap = max(BATCH_GAP, gap - 0.05)
            cur = min(C_MAX, cur + C_STEP)       # 加性增：试探更高并发
        else:
            # 前述重试都失败 → 逐条降级
            gap = min(max(gap, 0.3) * 2, 5.0)    # 指数退避，上限 5s
            cur = max(C_MIN, cur // 2)           # 乘性减：立刻降并发，别继续撞限流
            print("  第 %d 批重试仍失败 → 间隔提至 %.1fs，逐条查询" %
                  (start // BATCH_QUERY + 1, gap), flush=True)
            time.sleep(2)
            for sn in sns:
                try:
                    row = query_one(tab, sn)
                except Exception:
                    row = {"activated": "N", "warranty_end": "", "code": "ERR"}
                # 逐条兜底走旧接口、无 V20 权益：5000 按查无此机标记，其余按硬故障统计
                row.setdefault("notfound", str(row.get("code")) == CODE_NOT_FOUND)
                row.setdefault("v20_code", "")
                results[sn] = row
                n_total += 1
                if _is_hard(row.get("code")):
                    n_hard += 1
                if row.get("notfound"):
                    n_notfound += 1
                time.sleep(0.15)
        # 早停：已查足量且硬故障占比过高 → 会话/网关失效，中止以免整列误判
        if n_total >= 50 and n_hard / n_total > 0.5:
            sys.exit("⚠ 网关/会话硬故障占比 %.0f%%（%d/%d），疑似登录失效，已中止回写，B 列未被改动。"
                     % (100 * n_hard / n_total, n_hard, n_total))
        start += len(sns)
        print("  查询进度 %d/%d%s（并发 %d）" % (start, total, skip_note, cur), flush=True)
        if start < total and gap > 0:
            time.sleep(gap)

    values, stat = [], {"hit": 0, "miss": 0, "notfound": 0, "err": 0}
    for row0, sn, old in pairs:
        row = results.get(sn, {"activated": "N", "warranty_end": "", "code": "ERR"})
        if row.get("notfound"):
            # 华为系统查无此机（record=5000 且无 V20 权益）：单独标记，绝不写成「未激活」
            text, key = NOTFOUND_TEXT, "notfound"
        elif row["activated"] == "N":
            text, key = MISSING_TEXT, "miss"
        elif row["warranty_end"].strip():
            text, key = row["warranty_end"].strip().replace("-", "/"), "hit"
        else:
            # 已激活但官网没给保修日（如 OOW）：绝不能写成「未激活」
            text, key = "已激活·保修日待核", "err"
            print("  ⚠ 异常 屏幕第%d行 %s code=%s（已激活但官网无保修日，标记待核）" %
                  (row0 + 1, sn, row.get("code")), flush=True)
        stat[key] += 1
        values.append({"row": row0, "col": 1, "value_type": "STRING",
                       "string_value": text})

    # 清掉 A 列已空但 B 列还留着旧值的行（换清单时会残留）
    for row0, a, b in items:
        if not a and b:
            values.append({"row": row0, "col": 1, "value_type": "STRING",
                           "string_value": ""})
    # 安全阀：仅当硬故障码（登录失效/网关/网络）占比过高才拒绝回写；
    # 分散的 5000 查无此机是正常业务结果，不参与中止（已在上面单独分类标记）。
    hard_bad = [r for r in results.values() if _is_hard(r.get("code"))]
    if hard_bad and len(hard_bad) > len(results) * 0.15:
        sys.exit("⚠ %d/%d 条返回硬故障码（登录失效/网关/网络），已中止回写，B 列未被改动。"
                 % (len(hard_bad), len(results)))

    changed = sum(1 for v, (_, _, old) in zip(values, pairs)
                  if v["string_value"] != old)
    print("\n查询完成，用时 %.1f 秒" % (time.time() - t0))
    print("  已激活 %d / 未激活 %d / 查无此机 %d / 待核 %d" %
          (stat["hit"], stat["miss"], stat.get("notfound", 0), stat["err"]))
    print("  未激活文案：%s；查无此机文案：%s" % (MISSING_TEXT, NOTFOUND_TEXT))
    nf_rows = [(row0 + 1, sn) for row0, sn, _ in pairs
               if results.get(sn, {}).get("notfound")]
    if nf_rows:
        print("  查无此机 %d 条（B列标「%s」，请人工核对串号）：" % (len(nf_rows), NOTFOUND_TEXT))
        for screen_row, sn in nf_rows[:50]:
            print("    屏幕第%d行 %s" % (screen_row, sn))
        if len(nf_rows) > 50:
            print("    …另有 %d 条见 output.json" % (len(nf_rows) - 50))
    print("  与文档当前值相比变化 %d 行\n" % changed)
    # 一行机器可读摘要：MainAgent 只读这一行即可汇报，无需再回读明细。
    print("SUMMARY_JSON " + json.dumps({
        "rows": len(pairs), "uniq": total,
        "hit": stat["hit"], "miss": stat["miss"],
        "notfound": stat.get("notfound", 0), "pending": stat["err"],
        "changed": changed, "secs": round(time.time() - t0, 1),
        "c_start": BATCH_QUERY, "c_end": cur}, ensure_ascii=False), flush=True)
    write_back(values)
    print("\n完成。结果只在腾讯文档 B 列，本机未生成任何文件。")
    tab.close()


if __name__ == "__main__":
    main()
