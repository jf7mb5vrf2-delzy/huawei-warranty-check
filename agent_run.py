#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查激活 · Agent 编排适配层（Mac / 云主机通用，纯标准库）。

职责（只做编排，不重写业务）：
  1. 读 input.csv（Agent 用腾讯文档 MCP 读 A/B 列后落盘的快照）；
  2. 复用同目录 check_activation.py 的全部已验证逻辑：起 Chrome、登录探测、
     批量查询、判激活、取电子三包凭证保修截止日、安全闸门、降级/早停；
  3. 把原脚本的 read_doc/write_back 替换成「文件输入 / 内存捕获」，
     产出 output.json（全量 values + 仅变化的 changed_values + 预览）；
  4. 登录失效时把华为扫码页截图成 qr.png 并写 login_status.json，供 Agent 发给手机用户扫。

为什么不直接让脚本写腾讯文档：MCP 连接器只对 Agent 开放，独立脚本没有票据；
Agent 读表、脚本算结果、Agent 再用 MCP 回写，文件在两套文件系统间交接。

用法：
  python3 agent_run.py run input.csv output.json [--qr qr.png] [--login-timeout 300]
  python3 agent_run.py login [--qr qr.png] [--wait 300]
退出码：0=计算完成；2=安全闸门中止/登录超时/异常（output.json.ok=false）
"""
import sys
sys.dont_write_bytecode = True

import argparse
import base64
import csv
import io
import json
import os
import platform
import subprocess
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_activation as C  # noqa: E402

IS_MAC = platform.system() == "Darwin"
# Mac 沿用已验证的 9333；云主机用 9334，避开平台托管 Chrome 的 9222
C.PORT = int(os.environ.get("HW_PORT", "9333" if IS_MAC else "9334"))
VM_PROXY = "http://127.0.0.1:8118"
LOGIN_URL = ("https://id1.cloud.huawei.com/CAS/portal/loginAuth.html"
             "?reqClientType=27&loginChannel=27000000&regionCode=cn"
             "&lang=zh-cn&themeName=red&clientID=103843725"
             "&service=https%3A%2F%2Fconsumer.huawei.com%2Fcn%2Fsupport%2Fwarranty-query%2F")
STATUS_PATH = os.path.join(HERE, "login_status.json")
PID_PATH = os.path.join(HERE, "logs", "chrome.pid")
_BROWSER_PID = None


def log(*a):
    print("[agent_run %s]" % time.strftime("%H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------ 浏览器启动/清理
def patched_launch_browser():
    global _BROWSER_PID
    try:
        C.cdp_get("/json/version")
        return  # 已有实例在跑，直接复用
    except Exception:
        pass
    C.clear_stale_locks()
    exe = C.find_browser()
    if not exe and not IS_MAC:
        for c in ("/usr/local/bin/chromium", "/usr/bin/chromium",
                  "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"):
            if os.path.exists(c):
                exe = c
                break
    if not exe:
        sys.exit("没找到 Chrome/Chromium，可设环境变量 HW_BROWSER=/浏览器路径")

    args = [exe,
            "--remote-debugging-port=%d" % C.PORT,
            "--user-data-dir=%s" % C.PROFILE_DIR,
            "--no-first-run", "--no-default-browser-check",
            "--disable-popup-blocking",
            "--no-sandbox", "--disable-gpu", "--disable-crash-reporter",
            "--disable-dev-shm-usage",
            C.HOME]
    if not IS_MAC:
        args += ["--headless=new", "--window-size=1280,900",
                 "--proxy-server=%s" % VM_PROXY,
                 "--proxy-bypass-list=127.0.0.1;localhost"]

    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    child_env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
              "all_proxy", "ALL_PROXY"):
        child_env.pop(k, None)
    errlog = open(os.path.join(HERE, "logs", "chrome.log"), "ab")
    kw = dict(stdout=subprocess.DEVNULL, stderr=errlog, env=child_env)
    if platform.system() == "Windows":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(args, **kw)
    _BROWSER_PID = proc.pid
    try:
        with open(PID_PATH, "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass

    for _ in range(60):  # 最多等 30s
        try:
            C.cdp_get("/json/version")
            return
        except Exception:
            time.sleep(0.5)
    sys.exit("浏览器调试端口 %d 启动失败，见 logs/chrome.log" % C.PORT)


def cleanup_browser():
    """只清理使用本专用 profile 的 Chrome，绝不碰用户日常浏览器或平台 9222。"""
    global _BROWSER_PID
    pids = []
    if _BROWSER_PID:
        pids.append(_BROWSER_PID)
    try:
        with open(PID_PATH) as f:
            pids.append(int(f.read().strip()))
    except Exception:
        pass
    for pid in set(pids):
        try:
            os.killpg(os.getpgid(pid), 15)
        except Exception:
            try:
                os.kill(pid, 15)
            except Exception:
                pass
    time.sleep(1.2)
    for pid in set(pids):
        try:
            os.killpg(os.getpgid(pid), 9)
        except Exception:
            try:
                os.kill(pid, 9)
            except Exception:
                pass
    try:
        out = subprocess.run(["pgrep", "-f", "user-data-dir=%s" % C.PROFILE_DIR],
                             capture_output=True, text=True).stdout.split()
        for pid in out:
            try:
                os.kill(int(pid), 9)
            except Exception:
                pass
    except Exception:
        pass


# ------------------------------------------------------------ 扫码登录
def _write_status(**kw):
    kw["ts"] = time.strftime("%H:%M:%S")
    try:
        with open(STATUS_PATH, "w", encoding="utf-8") as f:
            json.dump(kw, f, ensure_ascii=False)
    except Exception:
        pass


def grab_qr(tab, qr_path):
    try:
        r = tab.call("Page.captureScreenshot", {"format": "png"})
        data = (r.get("result") or {}).get("data")
        if data:
            tmp = qr_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(base64.b64decode(data))
            os.replace(tmp, qr_path)
            return True
    except Exception as e:
        log("截图失败:", str(e)[:120])
    return False


def _sso_click(tab):
    expr = ("(()=>{const el=Array.from(document.querySelectorAll('span,a,div,button'))"
            ".find(e=>{const t=(e.textContent||'').trim();"
            "return /^登\\s*录/.test(t)&&t.length<=12});"
            "if(!el)return false;el.click();return true})()")
    try:
        return tab.js(expr, await_promise=False)
    except Exception:
        return False


def ensure_logged_in(tab, qr_path, timeout=300, doc_sn=None):
    """复刻 C.wait_login 的三步登录，但二维码页持续截图、窗口拉长到 timeout。"""
    doc_sn = doc_sn or []

    ok, _ = C.is_logged_in(tab)
    if not ok:
        tab = C.reload_and_recheck(tab)
        ok, _ = C.is_logged_in(tab)
    if not ok:
        _sso_click(tab)
        time.sleep(6)
        tab = C.ensure_page(tab, force=True)
        C.wait_page_ready(tab)
        ok, _ = C.is_logged_in(tab)
    if ok and doc_sn and not C.gateway_ready(tab, doc_sn):
        _sso_click(tab)
        time.sleep(6)
        tab = C.ensure_page(tab, force=True)
        C.wait_page_ready(tab)
        ok = C.gateway_ready(tab, doc_sn)
    if ok:
        _write_status(state="ok", detail="already logged in")
        return tab

    try:
        tab.call("Page.enable")
    except Exception:
        pass
    try:
        tab.call("Page.navigate", {"url": LOGIN_URL})
        time.sleep(4)
    except Exception:
        pass
    if IS_MAC:
        subprocess.run(["osascript", "-e",
                        'tell application "Google Chrome" to activate'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("需要扫码：二维码 ->", qr_path, "，最长等待", timeout, "秒")
    _write_status(state="waiting_qr", waited=0, qr=qr_path)

    start = time.time()
    last_shot = 0.0
    while time.time() - start < timeout:
        time.sleep(3)
        waited = int(time.time() - start)
        try:
            url = tab.js("location.href", await_promise=False) or ""
            if "ticket=" in url:
                settled = False
                for _ in range(8):  # 最多等 16s，让 回调->种cookie->跳回干净HOME 走完
                    time.sleep(2)
                    try:
                        u2 = tab.js("location.href", await_promise=False) or ""
                    except Exception:
                        u2 = ""
                    if "ticket=" not in u2 and "consumer.huawei.com" in u2:
                        settled = True
                        break
                if not settled:
                    try:
                        tab.call("Page.navigate", {"url": C.HOME})
                        time.sleep(4)
                        tab = C.fresh_tab()
                        C.wait_page_ready(tab)
                    except Exception:
                        pass
            try:
                txt = tab.js("document.body.innerText", await_promise=False) or ""
                if ("失效" in txt or "过期" in txt or "expired" in txt.lower()):
                    tab.js(
                        "(()=>{const es=[...document.querySelectorAll('a,button,div,span')];"
                        "const e=es.find(x=>/刷新|换一张|Refresh/i.test((x.textContent||'').trim())"
                        "&&(x.textContent||'').trim().length<=8);"
                        "if(e){e.click();return 1}return 0})()", await_promise=False)
                    time.sleep(3)
            except Exception:
                pass
            if waited - last_shot >= 3:
                grab_qr(tab, qr_path)
                last_shot = waited
            if C.is_logged_in(tab)[0]:
                if not doc_sn or C.gateway_ready(tab, doc_sn, tries=3):
                    _write_status(state="ok", waited=waited)
                    log("扫码登录成功，网关就绪，用时", waited, "秒")
                    return tab
        except SystemExit:
            raise
        except Exception:
            try:
                tab = C.fresh_tab()
            except Exception:
                pass
        _write_status(state="waiting_qr", waited=waited, qr=qr_path)

    _write_status(state="timeout", waited=timeout)
    raise SystemExit("等待扫码 %d 秒超时，B 列未改动。请重新运行 login 或重跑 run。" % timeout)


# ------------------------------------------------------------ CSV 解析（与原脚本一致）
def parse_csv(csv_text):
    rows = list(csv.reader(io.StringIO(csv_text)))
    items = []
    for row0, r in enumerate(rows[1:], start=1):  # 跳过表头 row=0
        a = r[0].strip().strip("'\"" ) if len(r) > 0 else ""
        b = r[1].strip() if len(r) > 1 else ""
        if a or b:
            items.append((row0, a, b))
    return items


# ------------------------------------------------------------ 正式跑一轮
def cmd_run(in_path, out_path, qr_path, login_timeout):
    with open(in_path, encoding="utf-8") as f:
        items = parse_csv(f.read())

    C.read_doc = lambda: items  # noqa: E731
    captured = {"values": []}

    def fake_write_back(values):
        captured["values"] = list(values)
        log("捕获待写单元格 %d 个（未实际写表）" % len(values))

    C.write_back = fake_write_back
    C.launch_browser = patched_launch_browser
    C.wait_login = lambda tab: ensure_logged_in(  # noqa: E731
        tab, qr_path, login_timeout, doc_sn=[a for _, a, _ in items])

    t0 = time.time()
    result = {"ok": False, "platform": platform.system(), "items": len(items),
              "missing_text": C.MISSING_TEXT}
    try:
        C.main()
        result["ok"] = True
    except SystemExit as e:
        result["reason"] = str(e) or "aborted"
    except Exception as e:  # noqa: BLE001
        result["reason"] = "EXC: %r" % e
        result["traceback"] = traceback.format_exc()[-1500:]
    finally:
        cleanup_browser()

    values = captured["values"]
    old_by_row = {r0: b for r0, _a, b in items}
    sn_by_row = {r0: a for r0, a, _b in items}
    changed, preview = [], []
    for v in values:
        row = v.get("row")
        new = v.get("string_value", "")
        old = old_by_row.get(row, "")
        if new != old:
            changed.append(v)
            preview.append({"screen_row": row + 1, "sn": sn_by_row.get(row, ""),
                            "old": old, "new": new})

    result.update({
        "elapsed_sec": round(time.time() - t0, 1),
        "n_values": len(values),
        "changed_count": len(changed),
        "changed_values": changed,
        "preview": preview,
        "values": values,
    })
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("=" * 56)
    print("ok=%s 用时%.1fs 待写%d 变化%d" %
          (result["ok"], result["elapsed_sec"], len(values), len(changed)))
    if not result["ok"]:
        print("中止原因：", result.get("reason"))
    else:
        for p in preview[:40]:
            print("  第%(screen_row)d行 %(sn)s | 旧[%(old)s] -> 新[%(new)s]" % p)
        if len(preview) > 40:
            print("  …另有 %d 行见 output.json" % (len(preview) - 40))
    print("结果已写：", out_path)
    return 0 if result["ok"] else 2


# ------------------------------------------------------------ 仅登录
def cmd_login(qr_path, wait):
    C.read_doc = lambda: []  # noqa: E731  纯登录，不读表
    C.launch_browser = patched_launch_browser
    try:
        C.launch_browser()
        tab = C.fresh_tab()
        C.wait_page_ready(tab)
        tab = C.ensure_page(tab)
        ensure_logged_in(tab, qr_path, wait, doc_sn=[])
        with open(os.path.join(HERE, ".login_ok"), "w") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
        log("登录态已保存到 profile：", C.PROFILE_DIR)
        return 0
    except SystemExit as e:
        log("登录未完成：", e)
        return 2
    finally:
        cleanup_browser()


def main():
    # 兼容简写：agent_run.py input.csv output.json
    if len(sys.argv) >= 2 and sys.argv[1] not in ("run", "login", "-h", "--help"):
        sys.argv.insert(1, "run")
    ap = argparse.ArgumentParser(description="查激活 Agent 编排适配层")
    sub = ap.add_subparsers(dest="cmd")

    pr = sub.add_parser("run", help="跑一轮查询并产出 output.json")
    pr.add_argument("input")
    pr.add_argument("output")
    pr.add_argument("--qr", default=os.path.join(HERE, "qr.png"))
    pr.add_argument("--login-timeout", type=int, default=300)

    pl = sub.add_parser("login", help="仅扫码登录/刷新登录态")
    pl.add_argument("--qr", default=os.path.join(HERE, "qr.png"))
    pl.add_argument("--wait", type=int, default=300)

    a = ap.parse_args()
    if a.cmd == "login":
        sys.exit(cmd_login(a.qr, a.wait))
    elif a.cmd == "run":
        sys.exit(cmd_run(a.input, a.output, a.qr, a.login_timeout))
    else:
        ap.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
