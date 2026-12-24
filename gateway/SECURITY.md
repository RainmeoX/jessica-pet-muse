# Security Policy

`muse-gateway` is an unofficial, experimental research project that bridges a user's own logged-in Muse (Meta) browser session to a local OpenAI- and Anthropic-compatible HTTP API. It is not affiliated with or endorsed by Meta.

Because this project handles your personal session cookies and exposes an API that can drive your Muse account, treat its local files and runtime state as sensitive credentials.

## What Is Stored Locally and Where

All persistent state lives in the repository root (unless overridden via CLI flags or environment variables), plus optional Windows logs in `%LOCALAPPDATA%`:

| File / Location | Sensitivity | Purpose |
|---|---|---|
| `cookies-muse.txt` (or `--cookies` / `MUSE_COOKIES`) | **Critical** | Plaintext Netscape-format browser cookies granting full access to your Muse account. Hot-reloaded on file modification. |
| `gateway-api-key.txt` | **High** | Plaintext random API key (`secrets.token_urlsafe(24)`) auto-generated on first boot unless `--api-key` or `MUSE_API_KEY` is provided. Grants access to the local gateway. |
| `gateway-nodes.json` (and legacy `gateway-node.json`) | **Medium** | Persistent `node_id` UUIDs registered as paired devices on your Muse account for connection-pool isolation. |
| `sessions.json` | **Low–Medium** | Maps truncated SHA-256 conversation hashes to Muse `session_id` UUIDs and timestamps. |
| `%LOCALAPPDATA%\muse-gateway\gateway.log` (and `.old`) | **Medium** | Captured stdout/stderr when launched via `scripts/start_gateway.cmd`. The startup no longer prints the API key (it only points to the key file), but **log files created before this fix may still contain a plaintext key** — delete/rotate old logs if unsure. |

Short-lived Muse WebSocket tokens (`auth_token` and `notary_token`, ~25 min TTL) are kept in memory only and are not written to disk.

## What Must Never Be Committed or Packaged

Never commit, share, or bake into a container image, archive, or bug report:

- `cookies-muse.txt` or any exported browser cookie file (`cookies*.txt`)
- `gateway-api-key.txt` or any `MUSE_API_KEY` value
- `gateway-nodes.json`, `gateway-node.json`, `sessions.json`, or `sessions.*.tmp`
- `gateway.log`, `gateway.log.old`, or any terminal/crash transcript (may contain the startup API key or WebSocket error details)
- Any `.env` files containing credentials or custom paths

Keep the working directory inside a user-private location (e.g. your OS user profile folder). On Windows, avoid placing the repository in world-readable directories (such as `C:\` root or shared folders) because the gateway does not set custom NTFS ACLs on files it creates.

## Threat Model

`muse-gateway` is designed strictly for **single-user, local loopback use**:

- **Loopback-only binding:** Binds to `127.0.0.1` by default (port `18081`). Do not expose it to a LAN or the internet (`--host 0.0.0.0` is unsupported for untrusted networks and can bypass the `Host` header check if a remote client spoofs `Host: localhost`).
- **Mandatory API key:** Every HTTP request requires `Authorization: Bearer <key>` or `x-api-key: <key>`, verified in constant time via `hmac.compare_digest`. Auth **fails closed**: if no API key is configured, every request is rejected with `503` (this covers importing `server:app` directly into ASGI runners without running the startup path).
- **Browser isolation:** `GatewayGuard` enforces a strict `Host` allowlist (`127.0.0.1`, `localhost`, `[::1]`, `::1`) to mitigate DNS rebinding and sends no CORS headers, preventing arbitrary websites from reading responses.
- **User's own cookies:** The gateway acts solely with the cookies you export from your own browser session; it does not store passwords or perform OAuth flows.
- **No local tool execution in the gateway:** When the model emits `client.invoke` for a registered `device_command`, the gateway **does not execute anything locally**. It only translates the event into an OpenAI `tool_calls` or Anthropic `tool_use` payload and returns it to the calling client (e.g., OpenCode or Claude Code), which owns all tool execution and user approval policies. Idle connections are closed automatically (`MUSE_IDLE_CLOSE`, default 300s) to limit cross-client invoke windows on the same account.

### Out of Scope

- **Malware or untrusted code running under the same OS user account:** Any process running as your user can already read `cookies-muse.txt`, `gateway-api-key.txt`, and `gateway.log` directly from disk.
- **Compromised calling clients:** Any client given the gateway API key can send prompts, register tool schemas for its turns, and access the Muse session.
- **Upstream Muse / Meta backend behavior:** Security of the remote Muse service or its account-level session/device model is outside this project's control.

## Reporting a Vulnerability

If you find a security issue in `muse-gateway` (for example, an authentication bypass, credential leak in logs/responses, SSRF, or unsafe handling of untrusted payloads):

1. **Do not** open a public issue with exploit details, cookies, tokens, or log dumps.
2. Use GitHub's **Private Vulnerability Reporting** (Security tab -> *Report a vulnerability*) on this repository if enabled, or contact the maintainer privately through their GitHub profile.
3. Include a clear description of the issue, affected file/line numbers, and minimal reproduction steps (with all secrets redacted).

This is a best-effort personal research project with no formal SLA, bug bounty, or security team, but valid reports will be reviewed and addressed as time permits.
