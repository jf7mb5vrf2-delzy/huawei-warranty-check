#!/usr/bin/env python3
"""登录态守卫：保证 9334 的华为会话可用，且永不因粗暴结束进程而丢会话。

用法：
  python3 login_guard.py check     # 只体检，不做任何改动（约 3-5 秒）
  python3 login_guard.py ensure    # 没 Chrome 就起、体检；页面正常却未登录→跳过重启+快照无效→自动密码直登 fast
  python3 login_guard.py close     # 【每次任务收尾必须调】优雅关闭，cookie 才会落盘
  python3 login_guard.py snapshot  # 把当前 cookie 存成快照（登录成功后调一次）

设计要点：
1. 唯一可信判据 = api_call(假串号) 的 responseCode（200/5000=已登录，500003/500004/403=未登录）。
   cookie 形态、页面文案都不可作为判据。
2. 会话保活靠"优雅关闭"：Session cookie(CASTGC/JSESSIONID) 只在正常退出时才写盘。
   kill -9 / 容器回收 会丢，这就是每天要重登 5 分钟的根因。
3. cookie 快照用 CDP Network.setCookie 注入（不是复制 profile 目录，目录复制因密钥绑定必失效）。
"""
import sys, os, json, time, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HERE = os.path.dirname(os.path.abspath(__file__))
# 关键：本机回过环必须直连，容器默认代理会让 127.0.0.1:9334 直接 Connection refused
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"):
    os.environ.pop(_k, None)
PORT = int(os.environ.get("HW_PORT", "9334"))
# check_activation 的默认端口是 9333，这里强制对齐，否则 check/ensure 会连错端口报 Connection refused
os.environ["HW_PORT"] = str(PORT)
PROFILE = os.path.join(HERE, ".hw_chrome_profile")
SNAPSHOT = os.path.join(HERE, "cookies_snapshot.json")
CHROME = "/usr/local/bin/chromium"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/146.0.0.0 Safari/537.36 DoubaoWorkVM")


def _cdp_alive():
    import urllib.request, urllib.error
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with op.open("http://127.0.0.1:%d/json/version" % PORT, timeout=4) as r:
            return b"Browser" in r.read()
    except Exception:
        return False


def start_chrome():
    """setsid 启动，跨 Bash 调用存活；清残留 SingletonLock。"""
    for f in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(PROFILE, f)
        try:
            os.unlink(p)
        except OSError:
            pass
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)
    args = [CHROME, "--remote-debugging-port=%d" % PORT, "--user-data-dir=" + PROFILE,
            "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--disable-crash-reporter",
            "--headless=new", "--user-agent=" + UA, "--window-size=1280,900"]
    subprocess.Popen(args, stdout=open("/tmp/chrome%d.log" % PORT, "a"),
                     stderr=subprocess.STDOUT, env=env, start_new_session=True,
                     stdin=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(1)
        if _cdp_alive():
            return True
    return False


def _landing(tab):
    """确保页面停在华为域名下，否则 fetch 的 credentials 不会带上站点 cookie。"""
    try:
        if "consumer.huawei.com" not in (tab.js("location.href") or ""):
            tab.call("Page.navigate", {"url": "https://consumer.huawei.com/cn/support/warranty-query/"})
            time.sleep(4)
            tab = _fresh()
    except Exception:
        pass
    return tab


def _fresh():
    import check_activation as C
    return C.fresh_tab()


def _probe():
    """体检并回传三要素：(ok, code, healthy)。

    healthy=False 表示 Chrome/页面本身不可用（该重启）；
    healthy=True 而 ok=False 表示页面正常、只是未登录（重启和注入快照都无效，应直登）。
    这两类失败以前被压成一个 False，导致每次白等一次 Chrome 重启。
    """
    import check_activation as C
    if not _cdp_alive():
        return False, "CHROME_DOWN", False
    try:
        tab = _landing(_fresh())
        ok, r = C.is_logged_in(tab)
    except Exception as e:
        # 端口有响应但页面不可用（半死）：必须当成不可用，交给 ensure 重启，不能抛出去
        print("CHROME_UNUSABLE", str(e)[:60])
        return False, "UNUSABLE", False
    return bool(ok), str(r.get("responseCode")), True


def check(verbose=True):
    """返回 True=已登录。不修改任何状态。"""
    ok, code, healthy = _probe()
    if verbose:
        if healthy:
            print("LOGIN_CHECK code=%s logged_in=%s" % (code, ok))
        elif code == "CHROME_DOWN":
            print("CHROME_DOWN")
        # CHROME_UNUSABLE 已在 _probe 内打印
    return ok


def _kill_port():
    """只结束监听本 PORT 的 Chrome（强特征匹配 remote-debugging-port=PORT），绝不碰平台 9222。"""
    try:
        subprocess.run("pkill -f 'remote-debugging-port=%d'" % PORT, shell=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        pass


def ensure():
    """尽力恢复到可用登录态。返回 True 表示可以开始查询。

    2026-12-14 定版分流（省 12~15 秒无效等待）：
      1. Chrome 不在 → 起。
      2. 体检三要素。ok 直接返回。
      3. healthy=False（页面半死）→ 重启 9334 再体检（这一步只在页面真坏时才值得做）。
      4. healthy=True 但未登录（500003/500004/403）→ **跳过重启**，重启对过期会话毫无作用。
      5. 注入快照 → 再体检（保留兜底）。
      6. 快照恢复无效 → **直接密码直登 fast**（内置凭据，约 4 秒），不再把 NEED_LOGIN 甩给外层。
      7. fast 也失败 → 才报 NEED_LOGIN。

    开关：HW_NO_AUTO_FAST=1 关闭第 6 步自动直登；HW_SKIP_SNAPSHOT=1 跳过第 5 步注入。
    """
    if not _cdp_alive():
        if not start_chrome():
            print("CHROME_START_FAIL"); return False
        print("CHROME_STARTED")
    ok, code, healthy = _probe()
    if ok:
        print("PROBE code=%s ok=True" % code)
        return True
    if not healthy:
        # 半死兜底：端口有响应但页面不可用 → 重启 9334 再试一次
        _kill_port()
        time.sleep(1)
        if start_chrome():
            print("CHROME_RESTARTED")
            ok, code, healthy = _probe()
            if ok:
                return True
    else:
        print("SKIP_RESTART code=%s（页面正常，重启无效）" % code)
    # 兜底：注入 cookie 快照（应对 profile 异常/会话被清）
    if os.path.exists(SNAPSHOT) and not os.environ.get("HW_SKIP_SNAPSHOT"):
        n = inject(SNAPSHOT)
        if n:
            ok, code2, _ = _probe()
            if ok:
                print("RECOVERED_BY_SNAPSHOT n=%d" % n)
                return True
            print("SNAPSHOT_INEFFECTIVE n=%d code=%s" % (n, code2))
    # 快照恢复无效 → 直接密码直登，不再让外层再跑一遍
    if not os.environ.get("HW_NO_AUTO_FAST"):
        print("AUTO_FAST 快照恢复无效，转密码直登")
        t0 = time.time()
        try:
            from login_auto import fast, DEFAULT_PHONE, DEFAULT_PASSWORD
            if fast(DEFAULT_PHONE, DEFAULT_PASSWORD):
                print("RECOVERED_BY_FAST %.1fs" % (time.time() - t0))
                return True
            print("FAST_FAILED %.1fs" % (time.time() - t0))
        except Exception as e:
            print("FAST_ERROR %s" % str(e)[:100])
    print("NEED_LOGIN：快照与密码直登均无效，需人工介入")
    return False


def inject(path):
    """用 CDP Network.setCookie 注入快照，返回成功条数。"""
    try:
        cookies = json.load(open(path))
    except Exception as e:
        print("SNAPSHOT_READ_ERR", str(e)[:80]); return 0
    tab = _fresh()
    tab.call("Network.enable")
    n = 0
    for c in cookies:
        p = {"name": c["name"], "value": c.get("value", ""),
             "domain": c.get("domain", ".huawei.com"), "path": c.get("path", "/"),
             "secure": bool(c.get("secure", True)), "httpOnly": bool(c.get("httpOnly", False))}
        e = c.get("expires")
        if e and e > 0:
            p["expires"] = e
        ss = c.get("sameSite")
        if ss in ("Strict", "Lax", "None"):
            p["sameSite"] = ss
        r = tab.call("Network.setCookie", p)
        if (r.get("result") or {}).get("success"):
            n += 1
    return n


def snapshot():
    tab = _landing(_fresh())
    r = tab.call("Network.getAllCookies")
    cookies = [c for c in ((r.get("result") or {}).get("cookies") or [])
               if "huawei" in c.get("domain", "")]
    json.dump(cookies, open(SNAPSHOT, "w"), ensure_ascii=False)
    print("SNAPSHOT_OK n=%d -> %s" % (len(cookies), SNAPSHOT))
    return len(cookies)


def close():
    """优雅关闭：Session cookie 落盘的唯一正确方式。"""
    if not _cdp_alive():
        print("ALREADY_CLOSED"); return
    try:
        _fresh().call("Browser.close")
        print("CLOSED_GRACEFULLY")
    except Exception as e:
        print("CLOSE_ERR", str(e)[:80])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        sys.exit(0 if check() else 2)
    elif cmd == "ensure":
        sys.exit(0 if ensure() else 2)
    elif cmd == "close":
        close()
    elif cmd == "snapshot":
        snapshot()
    else:
        print(__doc__)
