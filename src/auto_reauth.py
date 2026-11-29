#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Undermind 自动重授权引擎。

解决的问题：
  undermind 的 access_token 约 1 小时过期（可用 refresh_token 续期），
  但 refresh_token 在服务端有约一周的绝对有效期，到期必须重新走一次
  OAuth 授权码流。之前这一步需要人工点浏览器，现在由本模块自动完成：

  用系统 Edge 浏览器 + CDP(DevTools 协议) 驱动一个带【持久登录档案】
  (browser_profile/) 的浏览器：
    1. 打开 undermind 授权页；
    2. 自动检测并点击 "Allow access" 按钮；
    3. 回调打到本地 HTTP 服务器，自动换 token 并写 token.json。

  用户只需在档案第一次弹出时登录一次 undermind.ai 账号，之后整条链路
  全自动（无头模式），直到 undermind 的会话 cookie 本身过期才需要人
  再登录一次。

独立运行模式（测试用）:
  python auto_reauth.py <authorize_url> <redirect_port>
  自己起回调服务器并完成 code->token 交换，写 token.json。
"""
import os
import sys
import json
import time
import base64
import hashlib
import socket
import secrets
import threading
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import http.server

try:
    import websocket  # websocket-client
except ImportError:
    websocket = None

HERE = os.path.dirname(os.path.abspath(__file__)) if not getattr(sys, "frozen", False) \
    else os.path.dirname(os.path.abspath(sys.executable))
DATA_DIR = os.environ.get("UNDERMIND_DATA_DIR") or HERE
PROFILE_DIR = os.path.join(DATA_DIR, "browser_profile")
CDP_PORT_RANGE = (9330, 9340)
NAV_TIMEOUT = 30          # 等页面加载
HEADLESS_WAIT = 120       # 无头模式等 Allow 按钮出现（秒）
VISIBLE_WAIT = 900        # 可见模式（需人工登录）等待上限（秒）
TOKEN_URL = "https://api.undermind.ai/o/token/"
CLIENT_ID = "codex"


def log(*a):
    msg = " ".join(str(x) for x in a)
    try:
        print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), file=sys.stderr, flush=True)
    except Exception:
        pass


def find_edge():
    if sys.platform == "win32":
        cands = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
        ]
        for p in cands:
            if os.path.isfile(p):
                return p
    else:
        import shutil
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser", "brave-browser"):
            p = shutil.which(name)
            if p:
                return p
        for p in ("/usr/bin/microsoft-edge", "/usr/bin/google-chrome", "/usr/bin/chromium",
                  "/usr/bin/chromium-browser", "/snap/bin/chromium"):
            if os.path.isfile(p):
                return p
    return None


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Browser:
    """带持久档案的 Edge 实例，通过 CDP 控制。"""

    def __init__(self, headless=True):
        if websocket is None:
            raise RuntimeError("缺少 websocket-client，请安装 python3-websocket 或 pip install websocket-client")
        self.edge = find_edge()
        if not self.edge:
            raise RuntimeError("找不到 Chromium/Edge 浏览器")
        self.headless = headless
        self.proc = None
        self.ws = None
        self._id = 0
        self.port = None

    def start(self):
        self.port = _free_port()
        args = [
            self.edge,
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=" + PROFILE_DIR,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msSmartScreenOverlay",
            "--window-size=900,800",
            "about:blank",
        ]
        if self.headless:
            args.insert(1, "--headless=new")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 等 DevTools 端口就绪
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                r = urllib.request.urlopen("http://127.0.0.1:%d/json/version" % self.port, timeout=2)
                r.read()
                return
            except Exception:
                time.sleep(0.4)
        raise RuntimeError("Edge DevTools 端口未就绪")

    def _kill_tree(self):
        if self.proc:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                                   capture_output=True, timeout=15)
                else:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None

    def open_tab(self, url):
        """新开一个指向 url 的标签页并连上它的 websocket。"""
        req = urllib.request.Request(
            "http://127.0.0.1:%d/json/new?%s" % (self.port, urllib.parse.quote(url, safe=":/?&=")),
            method="PUT")
        try:
            target = json.loads(urllib.request.urlopen(req, timeout=8).read().decode())
        except Exception:
            # 旧版本 Edge 用 GET
            target = json.loads(urllib.request.urlopen(
                "http://127.0.0.1:%d/json/new?%s" % (self.port, urllib.parse.quote(url, safe=":/?&=")),
                timeout=8).read().decode())
        ws_url = target["webSocketDebuggerUrl"]
        self.ws = websocket.create_connection(ws_url, timeout=20)
        self._id = 0
        return target

    def send(self, method, **params):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + 20
        while time.time() < deadline:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("CDP %s error: %s" % (method, msg["error"]))
                return msg.get("result", {})
        raise RuntimeError("CDP %s timeout" % method)

    def navigate(self, url):
        self.send("Page.enable")
        self.send("Page.navigate", url=url)

    def eval_js(self, expr):
        r = self.send("Runtime.evaluate",
                      expression=expr, returnByValue=True, awaitPromise=False)
        return r.get("result", {}).get("value")

    def close(self):
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        self._kill_tree()


PROBE_JS = r"""
(() => {
  const btns = Array.from(document.querySelectorAll('button, input[type=submit], input[type=button]'));
  const allow = btns.find(el => /allow\s*access/i.test((el.textContent || '') + ' ' + (el.value || '')));
  const bodyText = document.body ? document.body.innerText : '';
  return JSON.stringify({
    ready: document.readyState,
    url: location.href,
    hasAllow: !!allow,
    needLogin: !allow && /sign in|log ?in|password|continue with/i.test(bodyText),
  });
})()
"""


def _wait_and_click_allow(b, wait_sec, log, wait_through_login=False):
    """轮询页面，出现 Allow access 就点掉。
    返回 'clicked' / 'login' / 'timeout'。
    wait_through_login=True 时（可见模式）不因登录页提前退出，一直等到用户
    登录完成、授权按钮出现并自动点击为止。"""
    deadline = time.time() + wait_sec
    need_login_since = None
    login_announced = False
    while time.time() < deadline:
        try:
            state = json.loads(b.eval_js(PROBE_JS) or "{}")
        except Exception as e:
            log("probe error:", repr(e))
            time.sleep(1)
            continue
        if state.get("ready") == "complete":
            if state.get("hasAllow"):
                log("检测到 Allow access 按钮，自动点击...")
                b.eval_js(
                    "(function(){const b=Array.from(document.querySelectorAll('button,input[type=submit],input[type=button]'))"
                    ".find(el=>/allow\\s*access/i.test((el.textContent||'')+' '+(el.value||'')));"
                    "if(b){b.click();return 'ok';}return 'no';})()")
                return "clicked"
            if state.get("needLogin"):
                if need_login_since is None:
                    need_login_since = time.time()
                if wait_through_login and not login_announced:
                    login_announced = True
                    log(">>> 请在弹出的浏览器窗口里登录你的 undermind.ai 账号（档案内只需登录这一次，之后全自动）")
                elif not wait_through_login and time.time() - need_login_since > 10:
                    return "login"  # 无头模式且确认没登录会话，尽早切换到可见模式
        time.sleep(1.2)
    return "timeout"


def run_auto_authorize(build_url, wait_token, log, force_visible=False):
    """
    完整的自动授权。
    build_url() -> 授权 URL（调用方生成 PKCE 并已挂好本地回调）
    wait_token(timeout) -> 等 token 就绪（回调由调用方的服务器处理）
    返回 True/False。策略：先无头试；若判定需要登录，则弹出可见窗口让人登录一次。
    """
    for headless in ([True, False] if not force_visible else [False]):
        b = None
        try:
            b = Browser(headless=headless)
            b.start()
            b.open_tab("about:blank")
            b.navigate(build_url())
            mode = "无头" if headless else "可见"
            log("auto-auth: %s 浏览器已打开授权页，等待授权按钮..." % mode)
            wait = HEADLESS_WAIT if headless else VISIBLE_WAIT
            r = _wait_and_click_allow(b, wait, log,
                                      wait_through_login=not headless)
            if r == "clicked":
                ok = wait_token(60)
                if ok:
                    log("auto-auth: 成功（%s 模式）" % mode)
                    return True
                log("auto-auth: 已点击但 token 未就绪，重试...")
            elif r == "login" and headless:
                log("auto-auth: 档案中没有登录会话，改弹可见窗口（需登录一次）...")
            elif r == "timeout":
                log("auto-auth: %s模式等待超时（%d 秒），%s"
                    % (mode, wait, "转可见模式重试" if headless else "放弃本轮"))
        except Exception as e:
            log("auto-auth error:", repr(e))
        finally:
            if b:
                b.close()
    return False


# ---------------- 独立运行模式（测试用） ----------------

class _CB(http.server.BaseHTTPRequestHandler):
    result = {}

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        if p.path == "/callback":
            q = urllib.parse.parse_qs(p.query)
            _CB.result = {"code": q.get("code", [""])[0], "state": q.get("state", [""])[0]}
            body = b"<h2>callback received</h2>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def _standalone(authorize_base, redirect_port):
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect_uri = "http://127.0.0.1:%d/callback" % redirect_port
    qs = {
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": redirect_uri,
        "scope": "mcp", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = authorize_base + "?" + urllib.parse.urlencode(qs)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", redirect_port), _CB)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def build_url():
        return url

    def wait_token(timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _CB.result.get("code"):
                body = urllib.parse.urlencode({
                    "grant_type": "authorization_code", "code": _CB.result["code"],
                    "redirect_uri": redirect_uri, "client_id": CLIENT_ID,
                    "code_verifier": verifier,
                }).encode()
                req = urllib.request.Request(TOKEN_URL, data=body, headers={
                    "Content-Type": "application/x-www-form-urlencoded"}, method="POST")
                tok = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
                tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
                with open(os.path.join(HERE, "token.json"), "w") as f:
                    json.dump(tok, f, indent=2)
                return True
            time.sleep(1)
        return False

    ok = run_auto_authorize(build_url, wait_token, log, force_visible=True)
    server.shutdown()
    print("RESULT:", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) >= 3:
        sys.exit(_standalone(sys.argv[1], int(sys.argv[2])))
    print("usage: auto_reauth.py <authorize_url> <redirect_port>")
