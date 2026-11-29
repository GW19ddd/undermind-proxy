#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Undermind 桌面助手（托盘应用版）。

形态：右下角系统托盘常驻小图标。
  - 左键点击图标 → 弹出当前状态气泡通知（不弹浏览器）。
  - 右键图标 → 设置菜单：
      状态（动态显示 token 剩余时间）
      🔑 一键授权（浏览器确认，仅授权时才弹）
      🤖 自动重授权（全自动）
      🔄 刷新 token
      🌐 打开设置页（浏览器，按需）
      ⚙ 开机自启（勾选开关，写 shell:startup 快捷方式）
      ⏹ 退出
后台职责：
  1. 持有本地 HTTP 服务(8800)：处理 OAuth 回调 + 提供设置页。
  2. 每 30 分钟自动续期 token（提前 1 小时内刷新）。
  3. refresh 失效时自动触发重授权引擎（Edge CDP 自动点 Allow access）。
  4. 与 mcp_proxy.py / undermind-mcp.exe 共用同一份 token.json。

单实例：若已有实例在跑，再次双击只会唤醒已有实例（不会叠进程）。
"""
import sys
import os
import json
import base64
import hashlib
import time
import threading
import subprocess
import webbrowser
import urllib.request
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _sanitize_desktop_env():
    """Drop Snap-injected GTK/GIO overrides inherited from GUI launchers.

    VS Code (snap) exports GTK/GIO paths pointing into /snap/code/... . When the
    system Python loads pystray/libappindicator with those paths, it mixes Snap
    and system libstdc++/libpthread and dies with a symbol lookup error before
    any tray icon or UI can appear.
    """
    exact_keys = (
        "GIO_MODULE_DIR", "GIO_EXTRA_MODULES", "GDK_PIXBUF_MODULE_FILE",
        "GDK_PIXBUF_MODULEDIR", "GTK_PATH", "GTK_EXE_PREFIX",
        "GTK_IM_MODULE_FILE", "GSETTINGS_SCHEMA_DIR", "LOCPATH",
    )
    for key in exact_keys:
        value = os.environ.get(key)
        if value is not None and "/snap/" in value:
            os.environ.pop(key, None)

    for key in tuple(os.environ):
        if key.startswith("SNAP_") or key.startswith("GIO_LAUNCHED_DESKTOP_FILE"):
            os.environ.pop(key, None)
    os.environ.pop("SNAP", None)

    for key in ("LD_LIBRARY_PATH", "LD_PRELOAD", "XDG_DATA_DIRS",
                "XDG_CONFIG_DIRS", "PYTHONPATH"):
        value = os.environ.get(key)
        if not value:
            continue
        parts = value.split(os.pathsep)
        if not any("/snap/" in part for part in parts):
            continue
        kept = [part for part in parts if "/snap/" not in part]
        if kept:
            os.environ[key] = os.pathsep.join(kept)
        else:
            os.environ.pop(key, None)


_sanitize_desktop_env()

# auto_reauth 依赖 websocket-client；缺失时不应导致管理器无法启动。
try:
    import auto_reauth
except ImportError:
    auto_reauth = None

# 跟随 exe 自身所在目录（PyInstaller 单文件模式 __file__ 指向临时解压目录）。
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("UNDERMIND_DATA_DIR") or HERE
LOG = os.path.join(DATA_DIR, "desktop.log")
TOKEN_FILE = os.path.join(DATA_DIR, "token.json")
AUTH_URL = "https://api.undermind.ai/o/authorize/"
TOKEN_URL = "https://api.undermind.ai/o/token/"
CLIENT_ID = "codex"
PORT = 8800
REDIRECT_URI = "http://127.0.0.1:%d/callback" % PORT
EXE_PATH = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)

_session = {}          # OAuth 会话: {verifier, state}
_last_error = ""
_server = None
_icon = None
_token_lock = threading.Lock()


def log(*a):
    msg = " ".join(str(x) for x in a)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def load_token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_token(tok):
    with _token_lock:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(tok, f, indent=2)
    log("token saved")


def token_post(data):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError("token endpoint %s: %s" % (e.code, e.read().decode("utf-8", "replace")[:300]))


def refresh_token(tok):
    rt = tok.get("refresh_token") if isinstance(tok, dict) else None
    if not rt:
        return None
    try:
        new = token_post({
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CLIENT_ID,
        })
        new["expires_at"] = int(time.time()) + int(new.get("expires_in", 3600))
        if "refresh_token" not in new:
            new["refresh_token"] = rt
        save_token(new)
        log("token refreshed")
        return new
    except Exception as e:
        global _last_error
        _last_error = "refresh failed: %s" % e
        log(_last_error)
        return None


def token_status():
    tok = load_token()
    auto = dict(_auto_state)
    if not tok:
        st = {"valid": False, "reason": "no token (需授权)"}
    else:
        exp = tok.get("expires_at", 0)
        if time.time() < exp - 60:
            st = {"valid": True, "expires_at": exp, "remaining": int(exp - time.time())}
        elif tok.get("refresh_token"):
            st = {"valid": False, "reason": "已过期，refresh 失效中 → 会自动重授权"}
        else:
            st = {"valid": False, "reason": "已过期且无 refresh_token（需重新授权）"}
    st["auto"] = auto
    return st


def status_text():
    """托盘菜单里动态显示的状态文案。"""
    st = token_status()
    if st["valid"]:
        m = int(st["remaining"] // 60)
        s = st["remaining"] % 60
        line = "● 状态：✅ 已授权（剩 %d 分%02d 秒）" % (m, s)
    else:
        line = "● 状态：⚠️ %s" % st.get("reason", "未授权")
    auto = st.get("auto") or {}
    if auto.get("running"):
        line += "  |  🤖 自动授权进行中..."
    elif auto.get("msg"):
        line += "  |  %s" % auto["msg"]
    return line


def pkce():
    v = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return v, c


def start_oauth():
    global _session
    v, c = pkce()
    state = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()
    _session = {"verifier": v, "state": state}
    qs = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": "mcp",
        "state": state,
        "code_challenge": c,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(qs)


def exchange_code(code):
    global _last_error
    if not _session.get("verifier"):
        raise RuntimeError("no oauth session, 请先点“一键授权”")
    tok = token_post({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "code_verifier": _session["verifier"],
    })
    tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    save_token(tok)
    _last_error = ""
    return tok


def refresh_loop():
    """每 30 分钟检查一次，提前 1 小时续期；refresh 失效则触发自动重授权。"""
    while True:
        time.sleep(1800)
        try:
            tok = load_token()
            if tok:
                exp = tok.get("expires_at", 0)
                if time.time() >= exp - 3600:
                    with _token_lock:
                        res = refresh_token(load_token())
                    if not res:
                        trigger_auto_reauth("refresh 失效，自动重授权")
            else:
                trigger_auto_reauth("无 token，自动授权")
        except Exception as e:
            log("refresh_loop error:", e)


# ---------------- 自动重授权引擎 ----------------

_auto_lock = threading.Lock()
_auto_state = {"running": False, "msg": ""}


def _auto_worker():
    global _auto_state, _last_error
    if not _auto_lock.acquire(blocking=False):
        log("auto-auth: 已有一轮在进行中，跳过")
        return
    try:
        _auto_state = {"running": True, "msg": "自动授权进行中..."}
        log("auto-auth: 开始自动授权流程")

        def build_url():
            return start_oauth()

        def wait_token(timeout):
            deadline = time.time() + timeout
            while time.time() < deadline:
                tok = load_token()
                if tok and tok.get("expires_at", 0) > time.time() + 30:
                    return True
                time.sleep(1)
            return False

        if auto_reauth is None:
            raise RuntimeError("websocket-client 缺失，自动重授权不可用；请用“一键授权”")
        ok = auto_reauth.run_auto_authorize(build_url, wait_token, log)
        if ok:
            _auto_state = {"running": False, "msg": "✅ 自动授权成功 %s" % time.strftime("%H:%M:%S")}
            _last_error = ""
            notify("✅ Undermind 自动授权成功", "token 已更新，MCP 客户端重连即可")
        else:
            _auto_state = {"running": False,
                           "msg": "❌ 自动授权未成功，请右键图标手动“一键授权”"}
            notify("⚠️ Undermind 自动授权失败", "请右键托盘图标，点“一键授权”手动完成")
            log("auto-auth: 最终失败")
    except Exception as e:
        _auto_state = {"running": False, "msg": "❌ 自动授权异常: %s" % e}
        log("auto-auth worker error:", repr(e))
    finally:
        _auto_lock.release()


def trigger_auto_reauth(reason=""):
    t = threading.Thread(target=_auto_worker, daemon=True)
    t.start()
    if reason:
        log("auto-auth triggered:", reason)


def notify(text, title="Undermind 桌面助手"):
    try:
        if _icon:
            _icon.notify(text, title)
    except Exception as e:
        log("notify failed:", e)


# ---------------- 开机自启 ----------------

def _startup_entry():
    """开机自启项：Windows 写 shell:startup 快捷方式；Linux 写 XDG autostart .desktop。"""
    if sys.platform == "win32":
        startup = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
        return os.path.join(startup, "Undermind Desktop.lnk")
    return os.path.join(os.path.expanduser("~"), ".config", "autostart", "undermind-proxy.desktop")


def autostart_enabled():
    return os.path.isfile(_startup_entry())


def set_autostart(enable):
    entry = _startup_entry()
    if enable:
        os.makedirs(os.path.dirname(entry), exist_ok=True)
        if sys.platform == "win32":
            ps = ("$s=(New-Object -COM WScript.Shell).CreateShortcut('%s'); "
                  "$s.TargetPath='%s'; $s.WorkingDirectory='%s'; $s.Save()"
                  % (entry, EXE_PATH, HERE))
            subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=30)
        else:
            content = (
                "[Desktop Entry]\nType=Application\nName=Undermind Desktop\n"
                "Comment=Undermind MCP token manager\n"
                "Exec=/usr/bin/python3 \"%s\"\nTerminal=false\n"
                "Categories=Utility;\nX-GNOME-Autostart-enabled=true\n"
                % EXE_PATH
            )
            with open(entry, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                os.chmod(entry, 0o644)
            except Exception:
                pass
        log("autostart enabled ->", entry)
    else:
        if os.path.isfile(entry):
            os.remove(entry)
        log("autostart disabled")
    return autostart_enabled()


# ---------------- 托盘 ----------------

def _tray_image():
    from PIL import Image, ImageDraw
    # 优先使用 undermind 官网真实 logo（favicon: https://www.undermind.ai/logo.png）。
    # 打包时通过 --add-data 内嵌到 sys._MEIPASS；非打包/外部放置时读 exe 同目录。
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(getattr(sys, "_MEIPASS", HERE), "undermind_logo.png"))
    candidates.append(os.path.join(HERE, "undermind_logo.png"))
    try:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "undermind_logo.png"))
    except Exception:
        pass
    for p in candidates:
        try:
            if p and os.path.isfile(p):
                im = Image.open(p).convert("RGBA")
                im.thumbnail((64, 64), Image.LANCZOS)
                canvas = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                canvas.alpha_composite(im, ((64 - im.width) // 2, (64 - im.height) // 2))
                log("tray icon loaded from", p)
                return canvas
        except Exception as e:
            log("tray icon load failed:", p, repr(e))
    # 回退：代码绘制的蓝底白 U（logo 文件缺失时）
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(37, 99, 235, 255))
    # 画一个白色 "U"
    d.rounded_rectangle([18, 14, 27, 40], radius=4, fill=(255, 255, 255, 255))
    d.rounded_rectangle([37, 14, 46, 40], radius=4, fill=(255, 255, 255, 255))
    d.ellipse([18, 24, 46, 52], outline=(255, 255, 255, 255), width=9)
    d.rectangle([18, 14, 46, 30], fill=(37, 99, 235, 255))
    d.rectangle([22, 14, 42, 32], fill=(37, 99, 235, 255))
    return img


def _open_page(icon=None, item=None):
    webbrowser.open("http://127.0.0.1:%d/" % PORT)


def _manual_auth(icon=None, item=None):
    url = start_oauth()
    webbrowser.open(url)
    log("manual auth opened")


def _manual_refresh(icon=None, item=None):
    def work():
        tok = load_token()
        res = refresh_token(tok) if tok else None
        if res:
            notify("✅ token 已刷新")
        else:
            notify("⚠️ 刷新失败，建议点“自动重授权”")
    threading.Thread(target=work, daemon=True).start()


def _toggle_autostart(icon=None, item=None):
    set_autostart(not autostart_enabled())
    notify("开机自启：%s" % ("已开启" if autostart_enabled() else "已关闭"))


def _exit(icon=None, item=None):
    log("exit requested from tray")
    try:
        icon.stop()
    except Exception:
        pass
    if _server:
        try:
            _server.shutdown()
        except Exception:
            pass
    os._exit(0)


def build_tray():
    try:
        import pystray
        from pystray import Menu, MenuItem as MI
    except ImportError as e:
        raise ImportError(
            "pystray not installed (%s). Install with: pip install pystray" % e
        )

    menu = Menu(
        MI(lambda item: status_text(), action=None, enabled=False),
        Menu.SEPARATOR,
        MI("🔑 一键授权（浏览器确认）", _manual_auth),
        MI("🤖 自动重授权（全自动）", lambda ic, it: trigger_auto_reauth("托盘手动触发")),
        MI("🔄 刷新 token", _manual_refresh),
        MI("🌐 打开设置页（浏览器）", _open_page),
        Menu.SEPARATOR,
        MI("⚙ 开机自启", _toggle_autostart, checked=lambda item: autostart_enabled()),
        MI("⏹ 退出", _exit),
    )
    icon = pystray.Icon("undermind", _tray_image(), "Undermind MCP 助手", menu)
    return icon


# ---------------- 设置页（浏览器，按需打开） ----------------

def build_page():
    st = token_status()
    if st["valid"]:
        remain = int(st["remaining"] // 60)
        status_html = "<span style='color:green'>✅ 已授权，约还剩 %d 分钟</span>" % remain
    else:
        status_html = "<span style='color:#c33'>⚠️ 未授权或已过期：%s</span>" % st.get("reason", "")
    auto_html = ("<div style='margin-top:6px;color:#555'>🤖 自动授权：%s</div>"
                 % (_auto_state.get("msg") or ("进行中..." if _auto_state.get("running") else "待命（token 失效时自动触发）")))
    html = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Undermind 设置</title>
<style>
body{font-family:-apple-system,"Segoe UI",sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#222}
h1{font-size:22px}button{font-size:15px;padding:10px 18px;margin:6px 8px 6px 0;cursor:pointer;border:0;border-radius:8px;background:#2563eb;color:#fff}
button.sec{background:#e5e7eb;color:#111}.box{border:1px solid #e5e7eb;border-radius:10px;padding:16px;margin:14px 0}
code{background:#f4f4f4;padding:2px 6px;border-radius:4px;word-break:break-all}pre{white-space:pre-wrap;font-size:13px}
</style></head><body>
<h1>Undermind MCP 设置</h1>
<div class="box"><b>当前状态：</b> __STATUS__<br><span id="err" style="color:#c33">__ERR__</span>__AUTO__</div>
<div class="box">
  <button onclick="auth()">🔑 一键授权（弹浏览器手动确认）</button>
  <button onclick="autoauth()">🤖 自动重授权（全自动）</button>
  <button class="sec" onclick="refresh()">🔄 刷新 token</button>
</div>
<div class="box"><h3>说明</h3>
<p>本程序常驻托盘（右上角/任务栏小图标），负责管理 undermind 登录凭证 <code>token.json</code>：
每 30 分钟自动续期；refresh_token 失效时自动弹浏览器完成重授权（首次需在弹出的窗口登录一次）。</p>
<p><b>直接关闭本页面不会退出程序</b>——它会在后台托盘图标继续运行。要彻底退出，请右键托盘图标选「退出」。</p>
<p>MCP 客户端（WorkBuddy / CodeBuddy / MCPHub / VS Code）通过同目录的
<code>undermind-mcp.exe</code>(stdio) 接入，共用这份 token。</p>
<p>token.json：<code>__TOKENFILE__</code></p>
</div>
<script>
function auth(){
  fetch('/authorize',{method:'POST'}).then(r=>r.json()).then(d=>{
    if(d.url){ var u=prompt('如浏览器未自动弹出，请复制此链接到浏览器打开：',d.url); }
    update();
  });
}
function autoauth(){
  fetch('/autoauth',{method:'POST'}).then(r=>r.json()).then(d=>{
    alert(d.msg || '自动授权已启动');
    update();
  });
}
function refresh(){ fetch('/refresh',{method:'POST'}).then(r=>r.json()).then(update); }
function update(){
  fetch('/status').then(r=>r.json()).then(d=>{
    document.getElementById('log').textContent=JSON.stringify(d,null,2);
  });
}
update();
</script></body></html>"""
    html = html.replace("__STATUS__", status_html)
    html = html.replace("__ERR__", _last_error)
    html = html.replace("__AUTO__", auto_html)
    html = html.replace("__TOKENFILE__", TOKEN_FILE)
    return html


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, build_page(), "text/html; charset=utf-8")
        elif u.path == "/status":
            self._send(200, token_status())
        elif u.path == "/callback":
            q = urllib.parse.parse_qs(u.query)
            if "error" in q:
                self._send(200,
                    "<h2>授权失败: %s</h2><p><a href='/'>返回</a></p>" % q["error"][0],
                    "text/html; charset=utf-8")
                return
            code = q.get("code", [""])[0]
            if q.get("state", [""])[0] != _session.get("state"):
                self._send(200, "<h2>state 不匹配，授权无效</h2>", "text/html; charset=utf-8")
                return
            try:
                exchange_code(code)
                self._send(200,
                    "<h2>Undermind 授权成功 ✅</h2><p>可以关闭此页。MCP 客户端重连 undermind 即可。</p>"
                    "<p><a href='/'>返回设置页</a></p>",
                    "text/html; charset=utf-8")
            except Exception as e:
                self._send(200, "<h2>换 token 失败</h2><pre>%s</pre>" % e, "text/html; charset=utf-8")
        else:
            self._send(404, "not found")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/authorize":
            url = start_oauth()
            try:
                webbrowser.open(url)
            except Exception as e:
                log("webbrowser.open failed:", e)
            self._send(200, {"url": url, "msg": "已尝试打开浏览器，若未弹出请手动复制链接"})
        elif u.path == "/autoauth":
            if _auto_state.get("running"):
                self._send(200, {"ok": False, "msg": "自动授权已在进行中，请等它跑完"})
            else:
                trigger_auto_reauth("设置页手动触发")
                self._send(200, {"ok": True, "msg": "自动授权已启动：将弹出 Edge 窗口（首次需在窗口里登录一次 undermind.ai，之后全自动）"})
        elif u.path == "/refresh":
            tok = load_token()
            res = refresh_token(tok) if tok else None
            self._send(200, {"ok": bool(res), "status": token_status()})
        elif u.path == "/shutdown":
            self._send(200, {"ok": True})
            threading.Thread(target=_exit).start()
        else:
            self._send(404, "not found")

    def log_message(self, *a):
        pass


# ---------------- 单实例保护（跨进程原子锁） ----------------
_singleton_handle = None


def acquire_singleton():
    """跨进程原子单实例锁，杜绝「点多次弹出多个实例」。
    返回 True=本进程是唯一实例；False=已有实例在跑；None=机制不可用，回退端口探测。
    Windows 用命名互斥体（原子、无竞态）；Unix 用 flock 文件锁。"""
    global _singleton_handle
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            # use_last_error=True 是必须的：否则 ctypes.get_last_error() 读不到
            # CreateMutexW 设置的 ERROR_ALREADY_EXISTS，会导致每个进程都误判为首个实例。
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            ctypes.set_last_error(0)
            handle = k32.CreateMutexW(None, True, "Local\\UndermindDesktopSingleton")
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                if handle:
                    k32.CloseHandle(handle)
                return False
            _singleton_handle = handle  # 持有句柄直到进程退出，防止锁被释放
            return True
        except Exception as e:
            log("singleton mutex unavailable (%s), fallback to port probe" % e)
            return None
    try:
        import fcntl
        os.makedirs(DATA_DIR, exist_ok=True)
        lock_path = os.path.join(DATA_DIR, "desktop.lock")
        fh = open(lock_path, "w")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _singleton_handle = fh
        return True
    except BlockingIOError:
        return False
    except Exception as e:
        log("singleton flock unavailable (%s), fallback to port probe" % e)
        return None


def main():
    global _server, PORT, REDIRECT_URI, _icon
    log("desktop manager starting (tray mode)...")
    # 单实例保护：原子锁优先；锁机制不可用时回退端口探测。
    sole = acquire_singleton()
    if sole is False:
        log("another instance already running, exit silently")
        sys.exit(0)
    if sole is None:
        for p in range(8800, 8810):
            try:
                r = urllib.request.urlopen("http://127.0.0.1:%d/status" % p, timeout=1)
                if r.status == 200:
                    log("existing instance on port %d, exit" % p)
                    sys.exit(0)
            except Exception:
                pass
    # 绑端口（处理 OAuth 回调 + 设置页）
    _server = None
    for p in range(PORT, PORT + 10):
        try:
            _server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            PORT = p
            REDIRECT_URI = "http://127.0.0.1:%d/callback" % p
            break
        except OSError:
            continue
    if _server is None:
        log("ERROR: cannot bind any port in %d..%d" % (PORT, PORT + 9))
        sys.exit(1)
    log("listening on port %d" % PORT)
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    threading.Thread(target=refresh_loop, daemon=True).start()
    # 启动时若 token 已失效，立即自动重授权
    if not token_status()["valid"]:
        log("token invalid at startup -> triggering auto reauth")
        trigger_auto_reauth("启动时 token 失效")
    # 托盘常驻（主线程）
    try:
        _icon = build_tray()
        log("tray icon started")
        _icon.run()
    except Exception as e:
        log("tray unavailable (%s), falling back to web UI mode" % e)
        sys.stderr.write("WARNING: tray icon unavailable (%s).\n" % e)
        sys.stderr.write("  Linux tray needs: pip install pystray\n")
        sys.stderr.write("  GNOME also needs: sudo apt install gnome-shell-extension-appindicator\n")
        sys.stderr.write("  Program keeps running in background (http://127.0.0.1:%d); closing this page will NOT stop it.\n" % PORT)
        sys.stderr.flush()
        try:
            webbrowser.open("http://127.0.0.1:%d/" % PORT)
        except Exception:
            pass
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
