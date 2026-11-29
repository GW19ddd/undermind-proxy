# undermind-proxy

Let **any MCP client** (WorkBuddy, CodeBuddy, Claude, Codex, VS Code, MCPHub …) talk to [undermind.ai](https://undermind.ai) over a local stdio proxy, without fighting OAuth client-registration restrictions.

## Why this exists

`https://mcp.undermind.ai/mcp` is a streamable-HTTP MCP server that requires OAuth2 bearer tokens. Its authorization server (`api.undermind.ai`) does **not** publish a Dynamic Client Registration endpoint (RFC 7591). WorkBuddy's built-in OAuth client requires DCR, so a direct connection always fails with:

```
Incompatible auth server: does not support dynamic client registration
```

This project sidesteps that entirely:

- `mcp_proxy.py` is a **stdio → streamable-HTTP** MCP proxy. It runs its own OAuth2 authorization-code flow with PKCE using undermind's pre-registered public client id `codex`, caches the token in `token.json`, and attaches a Bearer token to every forwarded request. The MCP client never touches OAuth.
- `undermind_desktop.py` is a small desktop helper that keeps `token.json` refreshed (every 30 min) and can fully re-authorize automatically via a persistent Chromium/Edge profile when the refresh token expires.

Both components share one `token.json`. Only the stdio proxy is required at runtime; the desktop helper is what makes the connection survive token expiry.

## Install

### Ubuntu / Debian (amd64)

```bash
sudo dpkg -i undermind-proxy_1.0.2_amd64.deb
sudo apt-get install -f          # resolves any missing dependencies
```

Installed files:

| Path | Purpose |
| --- | --- |
| `/usr/bin/undermind-mcp` | stdio proxy command for MCP clients |
| `/usr/bin/undermind-desktop` | desktop token manager (tray or Web UI) |
| `/usr/lib/undermind-proxy/` | Python sources and logo |
| `~/.config/undermind-proxy/` | `token.json`, logs, browser profile (per user) |

Launch the manager with `undermind-desktop` (or from the applications menu). It sits in the **system tray** as a small icon; closing the management page does **not** quit it — right-click the tray icon and choose "退出" to quit.

On GNOME the AppIndicator extension is required for the tray icon to appear; the package enables it automatically at install time if available. On XFCE/KDE the tray icon works out of the box. If no tray is available at all (e.g. headless), it falls back to a local Web UI at `http://127.0.0.1:8800/` and keeps running in the background.

### Windows (x86-64)

Unzip `undermind-proxy-windows-x64.zip` into any folder, then double-click `undermind-desktop.exe` (or `start_undermind.bat`). Keep one instance running in the background. Put a shortcut in `shell:startup` if you want it to start on login.

Double-clicking it several times will **not** open multiple windows: a singleton lock ensures only one manager runs per machine, and extra launches exit silently. To quit, right-click the tray icon and choose "退出".

The zip contains:

- `undermind-desktop.exe` — tray token manager
- `undermind-mcp.exe` — stdio proxy for MCP clients
- `start_undermind.bat`, `token.txt.example`, README

### From source (any platform)

```bash
pip install -r requirements.txt      # only for the desktop helper
python src/manual_oauth.py generate  # first-time authorization (see below)
python src/mcp_proxy.py              # stdio proxy
python src/undermind_desktop.py      # token manager
```

## Configure your MCP client

Point your client's `undermind` server entry at the stdio proxy:

```json
{
  "mcpServers": {
    "undermind": {
      "command": "/usr/bin/undermind-mcp"
    }
  }
}
```

On Windows use the absolute path to `undermind-mcp.exe`:

```json
{
  "mcpServers": {
    "undermind": {
      "command": "D:/path/to/undermind-proxy/undermind-mcp.exe"
    }
  }
}
```

Examples:

- **Codex:** `codex mcp add undermind --type stdio --command /usr/bin/undermind-mcp`
- **Claude Desktop / Cline / Continue / VS Code:** add a `mcpServers.undermind.command` entry as above.
- **WorkBuddy / CodeBuddy:** add or edit the `undermind` stdio entry in `mcp.json`.

## Authorization

1. Start the desktop manager. On first run it opens the management page at `http://127.0.0.1:8800/`.
2. Click **一键授权 / Authorize**. A browser window opens the undermind.ai login page; log in and approve.
   - The desktop manager runs outside any sandbox, so the `127.0.0.1:8800/callback` redirect is reachable and the token is saved automatically.
   - If you cannot reach the callback (e.g. the agent runs in an isolated sandbox), use the manual flow:
     ```bash
     python src/manual_oauth.py generate
     # open the printed URL, approve, copy the ?code=... from the address bar
     python src/manual_oauth.py exchange "<code-or-full-url>"
     ```
3. Reconnect `undermind` in your MCP client. `tools/list` should return the real undermind tools.

The access token expires in ~1 hour and is refreshed automatically. The refresh token is valid for about a week; the desktop helper's auto-reauth engine handles that too using a persistent browser profile. On first auto-reauth you may need to log into undermind.ai once in the popup browser window.

## Security

- `token.json`, `oauth_session.json`, `browser_profile/`, and `*.log` are **credentials/runtime data** and are deliberately excluded from this repository. Never commit them.
- The tools use undermind's pre-registered public `codex` client id. No client secret is stored anywhere.
- All callback servers bind to `127.0.0.1` only.

## Troubleshooting

- **`Incompatible auth server: does not support dynamic client registration`** — you are still connecting directly to `mcp.undermind.ai`. Switch the client entry to the local stdio proxy.
- **`redirect_uri mismatch`** — undermind rejected the local callback. Use the manual copy-paste flow above.
- **Client says "needs authentication" after a few days** — the refresh token expired. Start the desktop manager and use **一键授权** or **自动重授权**.
- **Multiple desktop managers competing for port 8800** — run only one instance; the manager has single-instance protection on Windows.
- **Icon click crashes instantly / app quits before showing the UI** — this happens when launched from a Snap app (e.g. VS Code) whose `GTK_PATH`, `GIO_MODULE_DIR` etc. point into `/snap/...`. The installed launcher and the Python source now strip those overrides before loading the tray. If you still see a crash, start it from a plain terminal to capture the error.

## Build from source

```bash
# Ubuntu amd64 .deb (needs dpkg-deb)
bash linux/build-deb.sh

# Windows exe zip
python windows/build_zip.py
```

## License

MIT
