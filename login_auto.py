#!/usr/bin/env python3
"""华为账号登录全自动脚本（把踩过的 DOM 坑全部固化）。

首选（无人值守、密码直登，实测约 10-20 秒）：
  python3 login_auto.py fast --phone <phone> --password <password>
  python3 login_auto.py fast --phone ... --password <password> --dry   # 只走到 CAS 面板，不提交

自检（发短信，需人给码）：
  python3 login_auto.py send --phone <phone>
  python3 login_auto.py code --phone <phone> --password <password> --code 800595

all = fast 的别名（无人值守默认走密码直登）。

固化的坑：
1. 页面里有 2 个 div.hwid-login-btn，第一个 0x0 隐藏；必须按 rect>10 筛可见元素再点。
2. class 含 hwid-disabled 不代表禁用，别用 class 判断。
3. 填手机号必须"真实鼠标点击 input + Input.dispatchKeyEvent{char} 逐字符"；
   insertText 会跑到别的输入框，descriptor.set 会让前端 model 不同步。
4. 「获取验证码」被同容器 input 覆盖，需提 pointerEvents/zIndex + elementFromPoint 确认 + 真实鼠标事件。
5. 短信登录后仍会弹「请输入密码」做二次验证；通过后再弹「是否信任此浏览器」，点「信任」。
6. 登录成功后务必 login_guard.py close 优雅关闭，否则 session cookie 不落盘、下次必失效。
7. tab() 优先选 CAS 域页并原样返回，绝不把已跳到 CAS 的标签页再导航回保修页。
8. CAS 首屏视觉是"短信验证码登录"，但密码 input 确实存在且只是未渲染：
   真正的用户名/密码是 width>40&&height>10 那两个；按可见性过滤后再挑。
9. CAS 提交按钮 JS click 无效，必须发真实鼠标事件；取面积最大的可见候选即可。
"""
import sys, os, json, time, argparse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import login_guard as G
import check_activation as C

HOME = C.HOME
CAS_HOST = "id1.cloud.huawei.com"

# 无人值守默认凭据：从环境变量读取，不在代码里写死（开源版本脱敏）。
DEFAULT_PHONE = os.environ.get("HW_PHONE", "")
DEFAULT_PASSWORD = os.environ.get("HW_PASSWORD", "")


# ----------------------------------------------------------------- 基础动作
def _pages():
    try:
        return [p for p in C.cdp_get("/json/list") if p.get("type") == "page"]
    except Exception:
        return []


def tab():
    """取当前工作标签页。优先返回停在 CAS 登录域的页并原样复用。"""
    pages = _pages()
    for pref in (CAS_HOST, "consumer.huawei.com", "huawei.com"):
        for p in pages:
            url = p.get("url") or ""
            if pref in url:
                t = C.Tab(p["webSocketDebuggerUrl"])
                return t if pref == CAS_HOST else G._landing(t)
    return G._landing(G._fresh())


def _href(t):
    try:
        return t.js("location.href") or ""
    except Exception:
        return ""


def _poll(fn, timeout, step=0.4):
    """轮询直到 fn 返回真值或超时；异常一律当作"还没好"。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(step)
    return None


def vis(sel=None, text=None):
    """返回第一个可见元素中心坐标；sel/text 二选一。"""
    if text is not None:
        js = ("(()=>{const v=[...document.querySelectorAll('div,span,a,button,p')]"
              ".filter(e=>e.textContent.trim()===%s).filter(e=>{const r=e.getBoundingClientRect();"
              "return r.width>10&&r.height>10});if(!v.length)return 'null';"
              "const r=v[0].getBoundingClientRect();"
              "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2,n:v.length})})()"
              % json.dumps(text))
    else:
        js = ("(()=>{const v=[...document.querySelectorAll(%s)].filter(e=>{"
              "const r=e.getBoundingClientRect();return r.width>10&&r.height>10});"
              "if(!v.length)return 'null';const r=v[0].getBoundingClientRect();"
              "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2,n:v.length})})()"
              % json.dumps(sel))
    out = tab().js(js)
    return None if out in (None, "null") else json.loads(out)


def click_at(t, x, y):
    for typ, btns in (("mouseMoved", 0), ("mousePressed", 1), ("mouseReleased", 0)):
        p = {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1}
        if btns:
            p["buttons"] = 1
        t.call("Input.dispatchMouseEvent", p)
        time.sleep(0.08)


def click(sel=None, text=None, label=""):
    d = vis(sel, text)
    if not d:
        print("MISS_CLICK %s" % (label or sel or text))
        return False
    click_at(tab(), d["x"], d["y"])
    return True


def fill(sel, value, label=""):
    """真实点击 + 逐字符键入（唯一可靠的填表方式）。"""
    d = vis(sel)
    if not d:
        print("MISS_INPUT %s" % (label or sel))
        return False
    t = tab()
    click_at(t, d["x"], d["y"])
    t.js("(()=>{const e=document.querySelector(%s);if(!e)return 0;"
         "const d=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value');"
         "d.set.call(e,'');e.dispatchEvent(new Event('input',{bubbles:true}));return 1})()" % json.dumps(sel))
    time.sleep(0.15)
    click_at(t, d["x"], d["y"])
    for ch in value:
        t.call("Input.dispatchKeyEvent", {"type": "char", "text": ch})
    time.sleep(0.4)
    got = t.js("(()=>{const e=document.querySelector(%s);return e?e.value:'-'})()" % json.dumps(sel))
    if got != value:
        print("FILL_MISMATCH %s got=%r want=%r" % (label, got, value))
        return False
    return True


# ----------------------------------------------------------------- CAS 密码面板
def _panel(t):
    """CAS 密码面板：按可见性取用户名/密码框与登录按钮，返回 dict 或 None。"""
    out = t.js("""(()=>{
      const vis=e=>{const r=e.getBoundingClientRect();return r.width>40&&r.height>10};
      const ins=[...document.querySelectorAll('input')].filter(vis);
      const u=ins.find(e=>e.type==='text'), p=ins.find(e=>e.type==='password');
      if(!u||!p)return 'null';
      const box=e=>{const r=e.getBoundingClientRect();
        return {x:r.x+r.width/2,y:r.y+r.height/2,w:r.width,h:r.height}};
      const txt=['登录','Log in','Log in ','Sign in','登 录'];
      let cands=[...document.querySelectorAll('div,span,button,a')]
        .filter(e=>txt.includes(e.textContent.trim())).filter(vis).map(box);
      if(!cands.length){
        cands=[...document.querySelectorAll('.hwid-login-btn,.hwid-btn-primary,button[type=submit],input[type=submit]')]
          .filter(vis).map(box);
      }
      if(!cands.length)return 'null';
      cands.sort((a,c)=>c.w*c.h-a.w*a.h);
      const ur=u.getBoundingClientRect();
      return JSON.stringify({u:{x:ur.x+ur.width/2,y:ur.y+ur.height/2},btn:cands[0],
        n:ins.length})})()""")
    if out in (None, "null"):
        return None
    try:
        return json.loads(out)
    except Exception:
        return None


def _fill_cas(t, phone, password):
    """JS 赋值 + dispatch input/change/blur（CAS 前端只认事件，不认 value 直改）。"""
    out = t.js("""(()=>{
      const vis=e=>{const r=e.getBoundingClientRect();return r.width>40&&r.height>10};
      const ins=[...document.querySelectorAll('input')].filter(vis);
      const u=ins.find(e=>e.type==='text'), p=ins.find(e=>e.type==='password');
      if(!u||!p)return 'null';
      const set=(e,v)=>{const d=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value');
        d.set.call(e,v);['input','change','blur'].forEach(k=>e.dispatchEvent(new Event(k,{bubbles:true})))};
      set(u,%s);set(p,%s);
      return JSON.stringify({u:u.value.length,p:p.value.length})})()"""
                % (json.dumps(phone), json.dumps(password)))
    if out in (None, "null"):
        return None
    try:
        return json.loads(out)
    except Exception:
        return None


# ----------------------------------------------------------------- 流程：密码直登
def fast(phone, password, dry=False):
    """单句柄密码直登。返回 True=已登录，False=失败，"dry"=演练到面板即停。"""
    t0 = time.time()

    def el():
        return time.time() - t0

    # 上游已登录就别折腾
    if not dry and G.check(verbose=False):
        print("ALREADY_LOGGED_IN t+%.1fs" % el())
        return True

    try:
        t = C.fresh_tab()
    except Exception as e:
        print("FAIL_TAB %s" % str(e)[:80])
        return False
    if "consumer.huawei.com" not in _href(t):
        try:
            t.call("Page.navigate", {"url": HOME})
        except Exception:
            pass
        time.sleep(3)
        try:
            t = C.fresh_tab()
        except Exception:
            pass
    print("S0 tab %s" % _href(t)[:70])

    # 1) 点登录入口：p.login-tips 只认 JS click
    hit = _poll(lambda: t.js("(()=>{const e=document.querySelector('p.login-tips');"
                             "if(!e)return 0;e.click();return 1})()"), 10, 0.5)
    if not hit:
        print("FAIL_LOGIN_ENTRY 未找到 p.login-tips（可能已登录）t+%.1fs" % el())
        return False
    print("S1 click_login %s t+%.1fs" % (hit, el()))

    # 2) 等跳到 CAS。全程复用同一句柄，不调 tab()
    if not _poll(lambda: CAS_HOST in _href(t), 20, 0.3):
        if G.check(verbose=False):
            print("ALREADY_LOGGED_IN（点入口未跳 CAS，说明本来有效）t+%.1fs" % el())
            return True
        print("FAIL_CAS_NOT_REACHED %s t+%.1fs" % (_href(t)[:70], el()))
        return False
    print("S2 cas_reached t+%.1fs" % el())

    # 3) 等 DOM 渲染出可见的用户名/密码框
    panel = _poll(lambda: _panel(t), 25, 0.4)
    if not panel:
        print("FAIL_PANEL 25s 内未见可见用户名/密码框 t+%.1fs" % el())
        return False
    print("S3 panel u=(%.0f,%.0f) btn=(%.0f,%.0f) %.0fx%.0f t+%.1fs"
          % (panel["u"]["x"], panel["u"]["y"], panel["btn"]["x"], panel["btn"]["y"],
             panel["btn"]["w"], panel["btn"]["h"], el()))
    if dry:
        print("DRY_STOP 未提交密码 t+%.1fs" % el())
        return "dry"

    # 4) 赋值（拿长度回读做自证，不符重填一次）
    got = _poll(lambda: _fill_cas(t, phone, password), 10, 0.5)
    if not got or got.get("u") != len(phone) or got.get("p") != len(password):
        print("RETRY_FILL got=%s" % got)
        got = _fill_cas(t, phone, password)
    if not got or got.get("u") != len(phone) or got.get("p") != len(password):
        print("FAIL_FILL got=%s want u=%d p=%d" % (got, len(phone), len(password)))
        return False
    print("S4 filled u=%d p=%d t+%.1fs" % (got["u"], got["p"], el()))

    # 5) 提交必须真实鼠标事件
    click_at(t, panel["btn"]["x"], panel["btn"]["y"])
    print("S5 submit_mouse (%.0f,%.0f) t+%.1fs"
          % (panel["btn"]["x"], panel["btn"]["y"], el()))

    # 6) 等回到站点域；仍在 CAS 就把页面错误文案打出来
    back = _poll(lambda: ("consumer.huawei.com" in _href(t) and CAS_HOST not in _href(t)), 40, 0.5)
    if not back:
        try:
            body = (t.js("document.body.innerText") or "").replace("\n", " ")
        except Exception:
            body = "-"
        print("FAIL_NO_JUMP body=%s t+%.1fs" % (body[:120], el()))
        return False
    print("S6 back_to_site t+%.1fs" % el())

    # 7) 信任浏览器（出现才点）
    try:
        body = t.js("document.body.innerText") or ""
        if "是否信任此浏览器" in body:
            click(text="信任", label="信任按钮")
            time.sleep(3)
    except Exception:
        pass

    ok = _poll(lambda: C.is_logged_in(t)[0], 20, 0.5)
    print("LOGIN_RESULT ok=%s t+%.1fs url=%s" % (bool(ok), el(), _href(t)[:60]))
    if ok:
        G.snapshot()
    return bool(ok)


# ----------------------------------------------------------------- 流程：短信
def goto_login():
    """从保修页点到 CAS 登录页。"""
    t = tab()
    if CAS_HOST in (t.js("location.href") or ""):
        return True
    if not click("p.login-tips", label="登录入口"):
        t.call("Page.navigate", {"url": HOME})
        time.sleep(3)
        if not click("p.login-tips", label="登录入口retry"):
            return False
    time.sleep(5)
    return CAS_HOST in (tab().js("location.href") or "")


def step_send(phone):
    """切短信面板 → 填手机号 → 发验证码。"""
    if not goto_login():
        print("FAIL_OPEN_LOGIN"); return False
    click("span.hwid-smsLogin-link", label="切短信面板")
    time.sleep(2.5)
    if not fill('input[type=text][placeholder*="手机号"]', phone, "手机号"):
        print("FAIL_PHONE"); return False
    d = tab().js("""(()=>{const c=[...document.querySelectorAll('span,div,a')]
      .filter(e=>e.textContent.trim()==='获取验证码').filter(e=>e.offsetParent!==null);
      if(!c.length)return 'null';
      const el=c.sort((a,b)=>a.childElementCount-b.childElementCount)[0];
      el.style.pointerEvents='auto';el.style.position='relative';el.style.zIndex='99999';
      const r=el.getBoundingClientRect();const cx=r.x+r.width/2,cy=r.y+r.height/2;
      const hit=document.elementFromPoint(cx,cy);
      return JSON.stringify({x:cx,y:cy,ok:hit===el||el.contains(hit)})})()""")
    if d in (None, "null"):
        print("FAIL_NO_CODE_BTN"); return False
    d = json.loads(d)
    if not d.get("ok"):
        print("WARN_CODE_BTN_COVERED")
    click_at(tab(), d["x"], d["y"])
    time.sleep(4)
    body = tab().js("document.body.innerText").replace("\n", " ")
    if "已经发送" in body or "重新获取" in body:
        print("SMS_SENT " + body[body.find("短信验证码"):body.find("短信验证码") + 40])
        return True
    print("FAIL_SEND body=" + body[:120])
    return False


def step_code(phone, password, code):
    """填码 → 登录 → 密码二次验证 → 信任浏览器。"""
    if not fill('input[type=text][placeholder*="短信验证码"]', code, "验证码"):
        print("FAIL_CODE_INPUT"); return False
    if not click(sel="div.hwid-login-btn", label="登录按钮"):
        print("FAIL_LOGIN_BTN"); return False
    time.sleep(7)
    body = tab().js("document.body.innerText")

    if "请输入密码" in body or "尚未信任" in body:
        print("STEP2_PASSWORD")
        if not password:
            print("NEED_PASSWORD_ARG"); return False
        if not fill('input[type=password]', password, "密码"):
            print("FAIL_PWD_INPUT"); return False
        if not click(text="验证", label="验证按钮"):
            print("FAIL_VERIFY_BTN"); return False
        time.sleep(7)
        body = tab().js("document.body.innerText")

    if "是否信任此浏览器" in body:
        print("STEP3_TRUST")
        click(text="信任", label="信任按钮")
        time.sleep(7)
        body = tab().js("document.body.innerText")

    ok = G.check(verbose=False)
    url = tab().js("location.href") or ""
    print("LOGIN_RESULT ok=%s url=%s" % (ok, url[:60]))
    if ok:
        G.snapshot()
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fast", "all", "send", "code"])
    ap.add_argument("--phone", default=DEFAULT_PHONE)
    ap.add_argument("--password", default="")
    ap.add_argument("--code", default="")
    ap.add_argument("--dry", action="store_true", help="只走到 CAS 面板，不提交密码")
    a = ap.parse_args()
    if a.cmd in ("fast", "all") and not a.password:
        a.password = DEFAULT_PASSWORD

    if not G._cdp_alive() and not G.start_chrome():
        print("CHROME_START_FAIL"); sys.exit(2)

    if a.cmd in ("fast", "all"):
        if not a.password:
            print("NEED_PASSWORD_ARG"); sys.exit(2)
        r = fast(a.phone, a.password, dry=a.dry)
        if r == "dry":
            sys.exit(0)
        if not r:
            print("FAIL_FAST 可改用 send/code 走短信验证码")
        sys.exit(0 if r is True else 2)
    if a.cmd == "send":
        sys.exit(0 if step_send(a.phone) else 2)
    if a.cmd == "code":
        if not a.code:
            print("NEED_CODE_ARG"); sys.exit(2)
        sys.exit(0 if step_code(a.phone, a.password, a.code) else 2)


if __name__ == "__main__":
    main()
