#!/usr/bin/env python3
"""
Manual OAuth helper for undermind.ai MCP.
Use this when the browser cannot reach a localhost callback server
(e.g. the agent runs in an isolated sandbox while the browser is on the host).

Usage:
  1. python manual_oauth.py generate
     -> prints an authorization URL and saves PKCE verifier/state to oauth_session.json
  2. Open that URL in your browser, click "Allow access"
  3. Browser will fail to reach localhost and show the address bar like:
        http://127.0.0.1:8123/callback?code=XXXX&state=YYYY
  4. Copy either the full URL or just the "code" value
  5. python manual_oauth.py exchange "<code-or-full-url>"
     -> exchanges the code for tokens and writes token.json
"""
import sys
import json
import base64
import hashlib
import os
import urllib.request
import urllib.error
import urllib.parse
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SESSION_FILE = os.path.join(HERE, "oauth_session.json")
TOKEN_FILE = os.path.join(HERE, "token.json")

AUTH_URL = "https://api.undermind.ai/o/authorize/"
TOKEN_URL = "https://api.undermind.ai/o/token/"
CLIENT_ID = "codex"
REDIRECT_URI = "http://127.0.0.1:8123/callback"


def pkce_pair():
    v = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return v, c


def cmd_generate():
    verifier, challenge = pkce_pair()
    state = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()
    session = {"verifier": verifier, "state": state, "created_at": time.time()}
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        json.dump(session, f, indent=2)
    qs = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": "mcp",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = AUTH_URL + "?" + urllib.parse.urlencode(qs)
    print(url)
    print(f"\nPKCE verifier saved to {SESSION_FILE}", file=sys.stderr)


def extract_code(text):
    text = text.strip()
    if "code=" in text:
        parsed = urllib.parse.urlparse(text)
        qs = urllib.parse.parse_qs(parsed.query)
        return qs.get("code", [""])[0]
    return text


def cmd_exchange(raw):
    code = extract_code(raw)
    if not code:
        print("Error: no code found in input", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(SESSION_FILE):
        print(f"Error: {SESSION_FILE} not found. Run 'generate' first.", file=sys.stderr)
        sys.exit(1)
    with open(SESSION_FILE, encoding="utf-8") as f:
        session = json.load(f)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "code_verifier": session["verifier"],
    }
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        tok = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "replace")
        print(f"HTTP {e.code}: {err[:500]}", file=sys.stderr)
        sys.exit(1)
    expires_in = tok.get("expires_in", 3600)
    tok["expires_at"] = int(time.time()) + expires_in
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        json.dump(tok, f, indent=2)
    print(f"Token saved to {TOKEN_FILE}")
    print(f"Expires at: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(tok['expires_at']))}")
    print("You can now reconnect undermind in WorkBuddy.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: manual_oauth.py generate | exchange '<code-or-url>'", file=sys.stderr)
        sys.exit(1)
    action = sys.argv[1]
    if action == "generate":
        cmd_generate()
    elif action == "exchange":
        cmd_exchange(sys.argv[2])
    else:
        print(f"Unknown action: {action}", file=sys.stderr)
        sys.exit(1)
