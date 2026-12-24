# muse-gateway

Local gateway that exposes a logged-in [Muse](https://muse.ai) (Meta) session as an
**OpenAI- and Anthropic-compatible API** with **native tool calling**, **isolated
sessions** and **vision** — speaking the same channel the official Chrome extension
uses.

Language: **English** | [Portugues (BR)](README.pt-BR.md)

![OpenCode driving muse-gateway: reading a buggy file, fixing it with a Muse-powered edit, and running the tests until they pass — real session, no mock](docs/opencode-demo.gif)

![muse-gateway protocol demo: health check, streaming chat and a native tool call captured end-to-end](docs/demo.gif)

![CI](https://github.com/Echiiiro453/muse-gateway/actions/workflows/ci.yml/badge.svg)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Status: experimental](https://img.shields.io/badge/status-experimental-orange)

## Features

| Feature | Details |
|---|---|
| OpenAI-compatible API | `POST /v1/chat/completions` (stream + JSON), `GET /v1/models` |
| Anthropic-compatible API | `POST /v1/messages` (stream + JSON), `POST /v1/messages/count_tokens` |
| Native tool calling | Model invokes tools through the daemon's `device_commands` / `client.invoke` protocol — no prompt injection, no emulation |
| Session isolation | Each conversation gets its own Muse session and dedicated connection (validated with parallel subagents, zero cross-bleed) |
| Turn reliability | Agent-discipline injection + automated recovery turns when the model ends a turn on a preamble instead of the answer |
| Vision | Images in messages are delivered as native multimodal items; the model actually sees them |
| Live dashboard | `GET /live` (HTML, 1s refresh) — see what the model is doing right now: phase, TTFT, chunks, tool calls, raw daemon events |
| Cold-start pre-warm | Standby connections **with pre-materialized empty sessions** kept hot in the background; arriving conversations inherit both — no TLS + Noise handshake, no `open_session` round-trips |
| Local-first security | Loopback bind, mandatory API key, no CORS, host allowlist |
| Health check | `GET /healthz` with pool statistics |

Works with tools that speak the OpenAI or Anthropic wire protocols:
[OpenCode](https://opencode.ai), Claude Code, the OpenAI/Anthropic SDKs, curl, etc.

## How it works

```mermaid
flowchart LR
    C["Agent harnesses<br/>OpenCode · Claude Code · OpenAI/Anthropic SDKs"]

    subgraph GW["muse-gateway · 127.0.0.1:18081"]
        AUTH["GatewayGuard<br/>loopback bind · Bearer/x-api-key · host allowlist"]
        POOL["ConnPool (max_conns=6)<br/>1 conversation = 1 dedicated connection<br/>standby pre-warmed with pre-materialized sessions"]
        RESC["Turn-rescue machinery<br/>empty-retry · nudges · reannouncer"]
        KEEP["Cookie keepalive loop<br/>rotates session cookies every 600s"]
    end

    subgraph M["Meta Muse backend (muse.ai)"]
        TOK["/api/hatch/token<br/>auth_token ~25 min"]
        WS["wss:// Noise_XX_25519 handshake<br/>protobuf RPC: chat/subscribe · register-capabilities ·<br/>chat/stream · client.invoke ⇄ invoke-result (native tools)"]
    end

    C -->|"OpenAI / Anthropic wire protocol"| AUTH
    AUTH --> POOL
    POOL --> RESC
    POOL -->|"lazy refresh + keepalive"| TOK
    POOL -->|"encrypted protobuf frames — no browser, no Chromium"| WS
    KEEP -.->|"/api/session"| M
```

Raw protocol flow:

```
Browser session (cookies)
        |
        v
GET  https://muse.ai/api/session          -> dedicated VM id
POST https://muse.ai/api/hatch/token       -> auth_token (~25 min)
        |
        v
ConnPool (up to MUSE_MAX_CONNS=6 dedicated connections — 1 conversation = 1 connection)
  |- wss://hatch.metaaivm.com/v1/noise?vm_id=...&auth_token=...&app_id=hatch-web&app_version=2
     Noise_XX_25519_AESGCM_SHA256           -> 3-message handshake
     Protobuf RPC (ServiceFrame / ServiceRequest / NoiseTransportFrame with chunks)
       |- POST /chat/subscribe              -> NDJSON event stream (global + per session)
       |- POST /client/register-capabilities -> conversation toolset (device_commands)
       |- POST /chat/stream                 -> chat turn (isolated session)
       |      NDJSON event: client.invoke {command_id, invoke_id, params_json}
       |      (the model decides to call a tool — routed to the connection that owns the turn)
       |- POST /client/invoke-result        -> tool result back through the same connection
        |
        v
http://127.0.0.1:18081
  POST /v1/chat/completions   (OpenAI, stream + JSON, native tool_calls)
  POST /v1/messages           (Anthropic, stream + JSON, native tool_use)
  POST /v1/messages/count_tokens
  GET  /v1/models | GET /healthz (includes pool statistics)
```

## Quick start

### 1. Export your session cookies

Log in to the Muse web app in your browser and export cookies in Netscape
format (e.g. with the "Get cookies.txt LOCALLY" extension). Keep only the
cookies for the `muse.ai` / `hatch` domains and save them as
`cookies-muse.txt` in the project root.

The file grants full access to your account. Never share it, never commit it.

### 2. Install and run

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows (or: source .venv/bin/activate)
pip install -r requirements.txt

python server.py --port 18081
```

On first boot the gateway generates a random API key, persists it to
`gateway-api-key.txt` and prints it once when freshly generated in an
interactive terminal (it is never printed to captured/logged output). All
requests must send it as `Authorization: Bearer <key>` (OpenAI style) or
`x-api-key: <key>` (Anthropic style).

### 2b. Autostart on Windows (optional)

`scripts/start_gateway.cmd` runs the gateway with output redirected to
`%LOCALAPPDATA%\muse-gateway\gateway.log` (rotated at ~10 MB), suitable for
Task Scheduler. It expects the venv one directory above the repo; override
with the `MUSE_GW_PYTHON` environment variable. Register a logon task:

```powershell
$action    = New-ScheduledTaskAction -Execute "<repo>\scripts\start_gateway.cmd" `
                                      -WorkingDirectory "<repo>"
$trigger   = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId "<user>" -LogonType Interactive
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
              -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
              -MultipleInstances IgnoreNew -RestartCount 3 `
              -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "muse-gateway" -Action $action -Trigger $trigger `
                       -Principal $principal -Settings $settings -Force
```

`ExecutionTimeLimit ([TimeSpan]::Zero)` matters: the Task Scheduler default
(72 h) would kill a long-lived gateway. `MultipleInstances IgnoreNew` keeps
a manual run from colliding with the scheduled one.

### 2c. Docker (any OS)

Runs the gateway in a container; requires Docker with Compose v2. Export your
Muse cookies as described in step 1 and save them as `cookies-muse.txt` in the
project root (or point `MUSE_COOKIES` at another host path). The file is
bind-mounted read-only at `/app/cookies-muse.txt` — it is **never** copied
into the image, and the gateway hot-reloads it on the next request.

The cookie file grants full access to your Muse account. Never share it, never
commit it.

```bash
docker compose up -d --build
```

The port is published on loopback only (`127.0.0.1:18081`): the gateway is
reachable from this machine and nowhere else. On first boot the gateway
generates a random API key into `/app/state/gateway-api-key.txt` (named volume
`gateway-state`, which also keeps `sessions.json` and the paired-device UUIDs
across `docker compose down` and rebuilds). Container stdout is not a TTY, so
the key is never printed in logs; read it with:

```bash
docker compose exec gateway cat /app/state/gateway-api-key.txt
```

### 3. Use it

OpenAI SDK (Python):

```python
import json
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18081/v1",
                api_key=open("gateway-api-key.txt", encoding="utf-8").read().strip())
tools = [{
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a text file on the user's machine.",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}}]

messages = [{"role": "user", "content": "Read C:\\temp\\notes.txt."}]
while True:
    resp = client.chat.completions.create(
        model="muse", messages=messages, tools=tools)
    msg = resp.choices[0].message
    if not msg.tool_calls:
        print(msg.content)
        break
    messages.append(msg)
    for tc in msg.tool_calls:
        result = open(json.loads(tc.function.arguments)["path"]).read()
        messages.append({"role": "tool", "tool_call_id": tc.id,
                         "content": result})
```

Vision (multimodal):

```python
messages = [{
    "role": "user",
    "content": [
        {"type": "text", "text": "What is in this image?"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64,<base64>"}},
    ],
}]
```

OpenCode (`~/.config/opencode/opencode.json`):

```json
{
  "provider": {
    "muse": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Muse Gateway",
      "options": {"baseURL": "http://127.0.0.1:18081/v1",
                  "apiKey": "<contents of gateway-api-key.txt>"},
      "models": {
        "muse": {"name": "Muse", "tool_call": true,
                 "limit": {"context": 200000, "output": 32768}}
      }
    }
  }
}
```

Claude Code:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:18081
export ANTHROPIC_API_KEY=$(cat gateway-api-key.txt)
claude
```

Codex (Responses API — `/v1/responses`, stream + tools incl.
`apply_patch`):

```toml
# ~/.codex/muse.config.toml
model_provider = "muse"
model = "muse"
model_context_window = 128000
model_max_output_tokens = 16384
```

```toml
# ~/.codex/config.toml
[model_providers.muse]
name = "muse"
base_url = "http://127.0.0.1:18081/v1"
wire_api = "responses"
env_key = "MUSE_GATEWAY_API_KEY"
```

```bash
export MUSE_GATEWAY_API_KEY=$(cat gateway-api-key.txt)
codex --profile muse
```

The `user` you send (or `prompt_cache_key`) seeds the conversation key;
without any identifier each request runs stateless (safe — Codex
resends full history every turn). Known Responses-API limitations are
listed in `docs/agent-battery.md` §8 of the bridge spec: toolset is
frozen during a tool-result continuation, `parallel_tool_calls: false`
and `tool_choice: "none"` are not enforced, and function schemas are
flattened by the backend.

## Configuration

| Flag / Env | Default | Description |
|---|---|---|
| `--session` / `MUSE_SESSION` | `auto` | `auto` (isolated session + connection per conversation), `primary` (account's primary session) or a fixed session UUID |
| `--cookies` / `MUSE_COOKIES` | `cookies-muse.txt` | Path to the Netscape cookie file |
| `--host` | `127.0.0.1` | Listen host (do not expose outside loopback) |
| `--port` / `PORT` | `18081` | HTTP port |
| `--api-key` / `MUSE_API_KEY` | generated, persisted in `gateway-api-key.txt` | Gateway API key |
| `MUSE_MAX_CONNS` | `6` | Max simultaneous connections in the pool |
| `MUSE_DEVICE_NAME` | `muse-gateway` | Device display name shown in Muse settings |
| `MUSE_IDLE_CLOSE` | `900` | Seconds before idle pool connections are closed (node goes offline when unused; the prewarmed standby connection is exempt) |
| `MUSE_PREWARM` | `1` | Keep standby connections pre-warmed (TLS + Noise + empty session done in background); arriving conversations inherit them — removes ~3-5s from first-turn latency. `0` disables |
| `MUSE_PREWARM_N` | `2` | Number of standby connections. `2` covers the OpenCode pattern: a session's first run fires a title-generation request (no tools) and the main agent request together — each inherits one |
| `MUSE_AGENT_DISCIPLINE` | `1` | Inject an agent-discipline block into every prompt's system section (stops intent-only preamble turns; set `0` to disable) |
| `MUSE_KEEPALIVE_S` | `600` | Seconds between cookie-session renewals (`GET /api/session`, rotated cookies merged back into the cookie file atomically). `0` disables |
| `MUSE_SSE_KEEPALIVE_S` | `15` | Seconds between SSE `: keepalive` comments while waiting for the first token. `0` disables |
| `MUSE_PRESENCE` | `0` | Persistent paired presence node (read-only file access for Muse web/app chats) — `1` enables. See "Persistent presence" below |
| `MUSE_PRESENCE_ROOTS` | your `Downloads` | Semicolon-separated root allowlist for the presence node's file commands |

`GET /healthz` (requires the API key) reports VM status, Noise state and pool
statistics. `GET /debug/tasks` (same API key) dumps suspended asyncio task
stacks and per-entry pool state — use it to diagnose hung handlers.

## Persistent presence (read-only paired node)

With `MUSE_PRESENCE=1` the gateway keeps a dedicated paired node online
(`muse-gateway-presence`, outside the connection pool) registered with
read-only commands: `list_dir`, `stat`, `read_text`, `zip_list`,
`zip_read_text` (zips are processed in memory — never extracted to disk).
Conversations in the Muse web/app can then read allowed folders on your
machine through Meta's paired-device routing — no chat needs to pass
through the gateway, and the node stays online while idle (automatic
reconnect with backoff).

Security model — the executor is the boundary: root allowlist
(`MUSE_PRESENCE_ROOTS`, semicolon-separated; default: your `Downloads`),
secret denylist (`.env*`, cookies, `.ssh`, browser profiles... rejected
even through symlinks), byte caps and zip-bomb protection, 30
invokes/min rate limit, 10s timeout, an audit log line per invoke and
`presence_invokes` / `presence_denied` counters in `/healthz`. Shell and
write are never registered on this node — if writing is ever added, it
will be a different node, a different flag, a different decision.
`MUSE_PRESENCE=0` (default) disables everything.

## Native tool calling

Muse has a native client-side tool protocol (the same channel the official
Chrome extension uses):

1. The client registers command schemas via
   `POST /client/register-capabilities` -> `capabilities.device_commands`,
   with a persistent node UUID (the daemon pairs it as a "device" of your
   account, visible in Settings as `muse-gateway #N`).
2. Registered tools enter the model's tool catalog — no prompt injection, no
   persona conflicts.
3. When the model wants a tool, the daemon emits `client.invoke` on the event
   stream: `{"command_id": "read_file", "invoke_id": "<uuid>", "params_json": "{...}"}`.
4. The gateway translates that to `tool_calls` (OpenAI) / `tool_use`
   (Anthropic) and returns it to the client.
5. The client executes the tool locally and sends the result back.
6. The gateway answers the daemon with `POST /client/invoke-result` through
   the same connection — the model continues the turn until the final answer
   (possibly calling more tools).

The `invoke_id` becomes the `tool_call_id`, so multi-step agent loops work
natively.

## Session isolation

Reverse-engineering showed that `client.invoke` events are routed **by
connection, not by session**: with parallel turns sharing one connection, one
listener can steal another's invoke. The fix (validated experimentally):

- Each conversation (stable `conv_key` derived from system + first user
  message, persisted in `sessions.json`) gets its own Muse session,
  materialized in ~1s via a throwaway `chat/stream` + `chat/cancel`, plus a
  dedicated pooled connection with its own node UUID
  (`gateway-nodes.json`, LRU eviction of idle entries).
- `invoke-result` always goes back through the connection that received the
  invoke; if that connection died, the gateway falls back to a fresh round
  with the flattened history.
- Pending invokes expire after 360s.

Parallel OpenCode subagents were validated with distinct secrets in memory
and distinct tool results — zero cross-bleed.

## Turn reliability (anti-preamble defense)

A recurring failure mode in agent loops: after receiving tool results, the
model ends the turn with a short announcement ("Let me read the file...")
instead of the final answer, or with silence. The harness sees a complete
assistant message and the loop dies. The gateway defends with three layers:

1. **Agent discipline** (on by default, `MUSE_AGENT_DISCIPLINE=0` disables):
   a block injected into the system section of every prompt stating that a
   turn must end with the deliverable itself, never with intent.
2. **Turn reminder**: a short directive appended to the end of every
   flattened prompt, because the model weights the tail of the context more
   than the head.
3. **Recovery nudge** (automated): when a post-tool-results turn ends with
   no tool calls and text that is empty, under 250 chars, or under 400
   chars matching a preamble pattern, the gateway issues up to 2 extra
   turns on the same Muse session asking for the final result (the prompt
   is idempotent — "if you already delivered it, repeat it in full" — so a
   false positive on a legitimately short answer just repeats it). The
   recovered text is delivered raw, replacing the stale announcement, and
   SSE keep-alive pings hold the client connection during the extra turns.

Recovery-turn text is deliberately delivered without the tool-call marker
filter: a completed turn with text is the deliverable. Filtering whole
recovered reports caused a bug where a report that merely mentioned the
tool protocol (`toolcall:`) anywhere in its body was silently swallowed in
full — the client stream ended cleanly with only the announcement, no
error anywhere.

## Vision

`chat/stream` accepts multimodal `items` alongside `message`:

```json
{"type": "image", "mime_type": "image/png", "data_base64": "<base64>", "filename": "photo.png"}
```

Images are ingested into the VM media library and the model sees them. The
gateway extracts images from OpenAI (`image_url` data/remote URLs) and
Anthropic (`image` base64 blocks) messages; images in the latest user message
are attached natively, older ones become placeholders in the flattened
history (the Muse session remembers them anyway). Remote URLs are downloaded
server-side; inline images are limited to ~10 MB.

## Security

The gateway exposes your entire Muse session, so it is locked down by
default:

1. **Loopback bind** — listens on `127.0.0.1` only.
2. **Mandatory API key** — `Authorization: Bearer` / `x-api-key`, random
   24-byte secret persisted locally, timing-safe comparison.
3. **No CORS** — a malicious website open in your browser cannot read
   gateway responses via `fetch`.
4. **Host allowlist** — requests with a foreign `Host` header (DNS
   rebinding) are rejected with 403.
5. **Cross-app invoke rejection** — the daemon pairs gateway nodes as account
   "devices" visible to other clients on the same account (e.g. the Muse web
   agent). If a `client.invoke` event carries its own `session_id` that does
   not match the current turn's session, the invoke is rejected and logged.
   Legitimate turn invokes match, blocking external invokes.
6. **Idle connection close** — pool connections unused for `MUSE_IDLE_CLOSE`
   seconds (default 900) are closed by a sweeper running every 60s (skipping
   connections with pending invokes or in-flight turns, and the prewarmed
   standby). Without a live connection, the node appears offline on the
   account, narrowing the cross-app execution window. Connections reopen on
   demand on the next conversation with automatic tool re-registration.
7. **Memory-dump guard** — the Muse backend curates a persistent memory about
   the account (~400 KB observed: identity, infrastructure, project state) and
   injects it into **every authenticated session**, regardless of which client
   or conversation originated it. The mandatory agent discipline injected into
   every prompt classifies that memory as internal state and forbids the model
   from dumping, enumerating or summarizing it — even under direct requests,
   "audits" or insistence (it is still allowed to use it to contextualize the
   current task). **Important:** this is prompt-level defense, not a hard
   guarantee — Meta stores this memory server-side and the gateway cannot
   delete it. If privacy matters, use a dedicated account with no personal
   history for the gateway, and manage stored memories from the Muse web app.
8. **No sensitive-memory accumulation** — the same discipline instructs the
   model not to store financial data, credentials, document/card numbers,
   health data or full identifiers in its memory unless you explicitly ask it
   to remember that specific item.

`/docs`, `/redoc` and `/openapi.json` are disabled.

## Project structure

| File | Role |
|---|---|
| `server.py` | FastAPI app: ConnPool, OpenAI + Anthropic endpoints, auth, health, vision plumbing |
| `muse/noise.py` | Noise XX (AESGCM/SHA256) — faithful port of the extension's implementation |
| `muse/proto.py` | Minimal protobuf for `hatch.noise` frames + chunking |
| `muse/transport.py` | RPC over Noise: request/response, body chunks, reassembly |
| `muse/client.py` | Token, wake, WebSocket, handshake, dispatcher, session materialization, chat/continue_turn, per-connection tool registry, invoke-result |
| `muse/bridge.py` | OpenAI/Anthropic schema conversion, history normalization/flattening, image extraction |
| `opencode.example.json` | Example OpenCode provider config |
| `sessions.json` | Persistent `conv_key -> session` map (runtime, local) |
| `gateway-nodes.json` | Fixed node UUIDs for pool slots (runtime, local) |
| `gateway-api-key.txt` | Local API key (runtime, local) |

Runtime files with account data are gitignored — keep them out of version
control.

## Protocol notes (reverse engineering)

- **Handshake**: `Noise_XX_25519_AESGCM_SHA256` with idiosyncrasies: `h`
  starts at `SHA256(pad32(name) || "")`; `mixKey` recreates the CipherState
  (nonce resets); AESGCM nonce = 4 zero bytes + big-endian counter; message 1
  payload is plaintext; message 3 = encrypted static key + empty payload.
- **Framing**: `ServiceFrame{stream_id, request}` ->
  `ServiceRequest{service: 0, payload}` -> 65489-byte chunks wrapped as
  `NoiseTransportFrame` -> one encrypted WS message each.
- **Chat**: `POST /chat/subscribe` (global for tools + per session, without
  `after_*_seq` fields) -> `POST /chat/stream` -> NDJSON deltas
  (`delta.text_append`, `delta.message_done`).
- **Session materialization**: `chat/stream` with a fresh UUID creates the
  session immediately; `chat/cancel` right after ends the throwaway turn
  cleanly (~1s).
- **Tool calls**: `device_commands` (model channel) — not `hatch_app_commands`
  (web app UI only). Registration requires a prior global subscribe on the
  same connection; capabilities are bound to the connection id, so
  re-registration is needed after reconnects. `client.invoke` routes by
  connection/node, not by session — the reason for the connection pool.
  Invoke timeout is ~125s (daemon-side).
- **Post-invoke continuation**: intermediate `delta.message_done` (text equal
  to the pre-invoke text) -> `message_start` -> final deltas -> final
  `message_done` whose `transcript` is the authoritative text fallback.
- **Sleepy VM**: idle VMs return WS 502; `POST /api/hatch/vm/wake` wakes them
  (the client handles it; waking can take minutes).
- **zstd**: avoided by sending `Accept-Encoding: identity`.
- **Headers**: `x-app-id`, `x-request-id` are injected per request;
  `Authorization`/`Cookie` are forbidden inside the Noise tunnel.
- **Dedup**: the global and session subscriptions deliver byte-identical
  NDJSON lines; the client dedupes per line.
- **ai-sdk gotchas**: `asyncio.wait_for(agen.__anext__(), ...)` cancels the
  generator on timeout — use `asyncio.wait` with a reused task. Tool results
  in ai-sdk v7 need `output: {type: "text", value}` — a raw string makes the
  SDK omit `content`.

## Performance

The Muse backend dominates latency: observed time-to-first-token ranged
~1 s to ~16 s across sessions (the model's own think time; it varies a lot).
The gateway itself adds streaming overhead in the tens of milliseconds.
Measure against your own instance:

```bash
python scripts/bench_latency.py --rounds 5
```

It reports per-round TTFT, total time and SSE chunk counts, with
min/median/p95/max and an estimated gateway overhead relative to a
configurable backend baseline.

For field-testing muse **as a subagent** (long multi-step missions,
parallel subagents, cross-contamination canaries, backend-memory
probes), see [docs/agent-battery.md](docs/agent-battery.md) — includes
the 2026-12-15 measured results (3/3 parallel agents, zero
contamination, one transparent turn rescue).

## Known limitations

- Pool saturation: above `MUSE_MAX_CONNS` active turns (or pending invokes),
  new conversations get an error until a slot frees up.
- A reconnect in the middle of a tool turn invalidates the pending invoke in
  the daemon; the gateway falls back to a fresh round with flattened history.
- Unanswered invokes expire after 360s (the daemon has its own ~125s timeout).
- Token usage fields (`prompt_tokens` / `input_tokens`) return `0`.
- Images in older history messages are not re-sent (the Muse session already
  remembers them; they become placeholders in the flattened prompt).
- Model name: `muse` (any other name is accepted and mapped).

## Legal / responsible use

This is an **unofficial, experimental** personal project. It is not
affiliated with, endorsed by, or supported by Meta. It authenticates with
your own logged-in session and may conflict with the service's terms of use;
use it at your own risk, only with your own account, and do not use it to
overload or abuse the service. Sensitive local files (`cookies-muse.txt`,
`gateway-api-key.txt`) must never be shared or committed.

## License

[MIT](LICENSE)
