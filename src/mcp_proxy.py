#!/usr/bin/env python3
"""
Local stdio -> streamable HTTP MCP proxy for undermind.ai.

Why this exists:
  WorkBuddy's built-in OAuth client REQUIRES the MCP server's auth server to
  support Dynamic Client Registration (RFC 7591). undermind's auth server
  (api.undermind.ai) does NOT expose a registration_endpoint, so WorkBuddy
  refuses to connect ("Incompatible auth server: does not support dynamic
  client registration"). This proxy bypasses WorkBuddy's OAuth stack entirely:
  it runs its own OAuth2 authorization-code flow (PKCE) and forwards MCP
  traffic over stdio to WorkBuddy, which no longer has to do any OAuth.

Flow:
  1. Start. If a valid cached token exists (token.json) -> go straight to (5).
  2. Otherwise start a local callback server on 127.0.0.1:<port> and print an
     undermind login URL to stderr + proxy.log.
  3. You open that URL in your (already logged-in) browser and approve.
     undermind redirects to http://127.0.0.1:<port>/callback with a code.
  4. Proxy exchanges the code for tokens, caches them in token.json.
  5. Proxy serves MCP over stdio; every request gets a Bearer token attached.

Env overrides:
  UNDERMIND_CLIENT_ID, UNDERMIND_REDIRECT_URI, UNDERMIND_AUTH_URL,
  UNDERMIND_TOKEN_URL, UNDERMIND_MCP_URL, UNDERMIND_PORT
"""
import sys
import os
import json
import base64
import hashlib
import secrets
import time
import threading
import urllib.request
import urllib.error
import urllib.parse
import http.server

# When packaged with PyInstaller (onefile), __file__ points into a temp
# extraction dir, so token.json/proxy.log must follow the executable instead.
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
# 凭证/日志目录：默认与脚本同目录（Windows 便携版行为）；
# Linux .deb 安装到只读 /usr/lib 时由启动器设置 UNDERMIND_DATA_DIR。
DATA_DIR = os.environ.get("UNDERMIND_DATA_DIR") or HERE
LOG = os.path.join(DATA_DIR, "proxy.log")
TOKEN_FILE = os.path.join(DATA_DIR, "token.json")

AUTH_URL = os.environ.get("UNDERMIND_AUTH_URL", "https://api.undermind.ai/o/authorize/")
TOKEN_URL = os.environ.get("UNDERMIND_TOKEN_URL", "https://api.undermind.ai/o/token/")
MCP_URL = os.environ.get("UNDERMIND_MCP_URL", "https://mcp.undermind.ai/mcp")
CLIENT_ID = os.environ.get("UNDERMIND_CLIENT_ID", "codex")
CALLBACK_PORT = int(os.environ.get("UNDERMIND_PORT", "8123"))

PROTOCOL_VERSION = "2025-06-18"
_session_id = None
TOKEN = None
token_event = threading.Event()


def log(*a):
    msg = " ".join(str(x) for x in a)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
    # mirror to stderr so the user (and maybe WorkBuddy UI) can see it
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def pkce_pair():
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge


def load_token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_token(tok):
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(tok, f, indent=2)
        log("token saved to", TOKEN_FILE)
    except Exception as e:
        log("WARN failed to save token.json:", e)


def token_post(data):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")
        log("token endpoint HTTP", e.code, err[:500])
        raise RuntimeError("token endpoint %s: %s" % (e.code, err[:300]))


def refresh_if_possible(tok):
    """Return refreshed token dict or None if refresh is not possible/failed."""
    if not isinstance(tok, dict):
        return None
    exp = tok.get("expires_at", 0)
    if time.time() < exp - 60:
        return tok
    rt = tok.get("refresh_token")
    if not rt:
        return None
    try:
        log("refreshing access token...")
        new = token_post({
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CLIENT_ID,
        })
        new["expires_at"] = int(time.time()) + int(new.get("expires_in", 3600))
        if "refresh_token" not in new and rt:
            new["refresh_token"] = rt
        save_token(new)
        return new
    except Exception as e:
        log("refresh failed:", e)
        return None


def do_oauth():
    """Run the full authorization-code + PKCE flow. Returns token dict."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)

    # Bind a free local port for the callback.
    server = None
    port = CALLBACK_PORT
    last_err = None
    for p in range(CALLBACK_PORT, CALLBACK_PORT + 10):
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", p), _CallbackHandler)
            port = p
            break
        except OSError as e:
            last_err = e
            continue
    if server is None:
        raise RuntimeError("cannot bind local callback port: %s" % last_err)

    redirect_uri = "http://127.0.0.1:%d/callback" % port
    qs = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": "mcp",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = AUTH_URL + "?" + urllib.parse.urlencode(qs)

    # share context with the handler
    _CallbackHandler.ctx = {
        "state": state,
        "verifier": verifier,
        "redirect_uri": redirect_uri,
        "result": {},
        "ev": threading.Event(),
    }

    log("=" * 60)
    log("UNDERMIND AUTHORIZATION REQUIRED")
    log("Open this URL in your BROWSER (must be logged into undermind.ai):")
    log(url)
    log("Then approve the connection. Waiting for callback at %s ..." % redirect_uri)
    log("(This URL is also saved in proxy.log)")
    log("=" * 60)

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        _CallbackHandler.ctx["ev"].wait(timeout=600)
    finally:
        server.shutdown()
        server.server_close()

    res = _CallbackHandler.ctx["result"]
    if "token" in res:
        tok = res["token"]
        tok["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
        save_token(tok)
        return tok
    if "error" in res:
        raise RuntimeError("OAuth failed: %s" % res["error"])
    raise RuntimeError("OAuth timed out (no callback within 600s). Re-run and try again.")


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    ctx = None  # set in do_oauth

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        q = urllib.parse.parse_qs(parsed.query)
        ctx = self.ctx or {}
        if "error" in q:
            ctx["result"]["error"] = q["error"][0]
            body = ("<html><body style='font-family:sans-serif'>"
                    "<h2>Undermind authorization failed</h2>"
                    "<p>Error: <code>%s</code></p>"
                    "<p>Common cause: redirect_uri mismatch. undermind may only "
                    "allow its own pre-registered redirect URIs. If so, the local "
                    "proxy approach cannot work and you should contact "
                    "support@undermind.ai or use an agent undermind officially "
                    "supports (ChatGPT/Claude/Codex).</p></body></html>"
                    % q["error"][0]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            ctx.get("ev") and ctx["ev"].set()
            return
        code = q.get("code", [""])[0]
        if q.get("state", [""])[0] != ctx.get("state"):
            ctx["result"]["error"] = "state mismatch"
            self.send_response(400)
            self.end_headers()
            ctx.get("ev") and ctx["ev"].set()
            return
        try:
            tok = token_post({
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": ctx["redirect_uri"],
                "client_id": CLIENT_ID,
                "code_verifier": ctx["verifier"],
            })
            ctx["result"]["token"] = tok
            body = ("<html><body style='font-family:sans-serif'>"
                    "<h2>Undermind authorization successful.</h2>"
                    "<p>You can close this tab and return to WorkBuddy. "
                    "The connector will now be ready.</p></body></html>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            ctx["result"]["error"] = str(e)
            body = ("<html><body style='font-family:sans-serif'>"
                    "<h2>Token exchange failed</h2><pre>%s</pre></body></html>"
                    % str(e)).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        ctx.get("ev") and ctx["ev"].set()

    def log_message(self, *args):
        pass


def parse_sse(body):
    result = None
    for line in body.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            try:
                obj = json.loads(data)
                if isinstance(obj, dict) and obj.get("jsonrpc") == "2.0" and "id" in obj:
                    result = obj
            except Exception:
                pass
    return result


def access_token():
    if isinstance(TOKEN, dict):
        return TOKEN.get("access_token", "")
    return ""


def forward(req):
    global _session_id
    token = access_token()
    data = json.dumps(req).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Mcp-Protocol-Version": PROTOCOL_VERSION,
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if _session_id:
        headers["Mcp-Session-Id"] = _session_id

    r = urllib.request.Request(MCP_URL, data=data, headers=headers, method="POST")
    try:
        resp = urllib.request.urlopen(r, timeout=90)
        ct = resp.headers.get("Content-Type", "")
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid:
            _session_id = sid
        body = resp.read().decode("utf-8", "replace")
        if "text/event-stream" in ct:
            parsed = parse_sse(body)
            return parsed if parsed is not None else {
                "jsonrpc": "2.0", "id": req.get("id"),
                "error": {"code": -32603, "message": "no jsonrpc message in SSE"}
            }
        return json.loads(body)
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")
        log("HTTPError", e.code, err[:500])
        return {"jsonrpc": "2.0", "id": req.get("id"),
                "error": {"code": -32000, "message": "HTTP %s: %s" % (e.code, err[:300])}}
    except Exception as e:
        log("Error", repr(e))
        return {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": -32603, "message": repr(e)}}


def handle(req):
    method = req.get("method")
    if method == "initialize":
        authorized = token_event.is_set()
        return {
            "jsonrpc": "2.0", "id": req.get("id"),
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}} if authorized else {},
                "serverInfo": {"name": "undermind-proxy", "version": "0.2.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if not token_event.is_set():
        return {"jsonrpc": "2.0", "id": req.get("id"),
                "error": {"code": -32000,
                          "message": "undermind 尚未授权：请在浏览器打开 proxy.log 中的授权链接完成登录，然后在 WorkBuddy 里重连 undermind。"}}
    return forward(req)


def stdin_loop():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            log("bad stdin line:", line[:200])
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def main():
    global TOKEN
    TOKEN = load_token()
    if not refresh_if_possible(TOKEN):
        # no usable cached token -> run OAuth (blocks until browser auth or timeout)
        TOKEN = do_oauth()
    token_event.set()
    log("=== proxy ready, token cached, serving MCP over stdio ===")
    stdin_loop()


if __name__ == "__main__":
    main()
