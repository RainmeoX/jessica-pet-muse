# Performance notes

Latency profile of muse-gateway, based on measurements taken on
2026-12-14. The short version: the Meta backend's think time dominates
warm turns; the gateway's own streaming overhead is small, and its
cold-start connection cost is now off the critical path.

## Measured latency (structured bench, post-optimization)

Run with `scripts/bench_latency.py` against the live gateway:

- **Warm turns** (same conversation, connection + session hot):
  TTFT **645-700 ms** in the stable case, with occasional jumps to
  1.1-2.0 s — those jumps are backend think-time variance, since no
  setup work remains on the gateway side.
- **First turn of a conversation with cached session + adopted standby
  connection**: TTFT ~**4.0 s**, while the same conversation's warm
  median is 0.66 s.
- **First turn of a new conversation inheriting a fresh standby
  connection + pre-materialized session**: TTFT **1.6-2.0 s** in 3/5
  structured-bench runs (median 1.76 s); the remaining runs landed at
  3.8 s and 15.8 s. Adoption + inheritance worked in 5/5 runs.
- **Repeat turn of an already-warm conversation**: TTFT ~**0.7-0.8 s**
  (cold penalty gone).

Interpretation: the gateway's connection AND session setup cost no
longer sits on the first-turn critical path — the standby pre-warm
(connection + pre-materialized session) + shared token cache moved it
to background. The residual first-turn penalty (~1.6-2 s in the good
case, with backend-variance outliers above) is **backend think time on
a session's first served turn**, not gateway work.

Earlier same-day observations on the pre-optimization build: TTFT
1.2 s / 2.1 s / 6.0 s, with the first turn after a gateway restart at
the high end (~6 s) — consistent with the removed cold-connection
block.

In the streaming path (`chat_events()` / `run_chat_round()` in
`server.py`), events are forwarded as they arrive from the backend;
while the model is still thinking, the gateway emits keep-alive pings
rather than buffering output.

## Cold-start optimizations (implemented 2026-12-14)

- **Standby pre-warm with pre-materialized sessions** (`MUSE_PREWARM=1`,
  `MUSE_PREWARM_N=2`): at startup the pool connects N spare Muse
  connections (token + TLS + WSS + Noise) **and materializes an empty
  session on each** (the same `chat.stream` + `cancel` dance used for
  every conversation, run in the background). The first arriving
  conversations inherit BOTH: their first turn skips the handshake, the
  `open_session` round-trips, and part of the backend session warm-up.
  Replacements are re-warmed in the background after every adoption.
  Log trace: `standby adotada por conv:... (slot N, sessao X herdada)` /
  `sessao standby X materializada`.
  - Why N=2 (dogfood finding, 2026-12-14): a session's first
    `opencode run` fires TWO gateway requests nearly simultaneously —
    a title-generation request (no tools, ~3k chars) and the main agent
    request (with tools, ~13k chars). With a single standby the title
    request consumed it and the main conversation was born cold on
    every measured task. With N=2 both inherit; live verification
    after the change showed both requests with inherited sessions.
  - Structured bench (5 fresh first-turns, each adopting the standby;
    warm control): **1.6-2.0 s in 3/5 runs** — a median gain of ~2 s
    over the connection-only path — with one run at 3.8 s and one
    outlier at 15.8 s. Warm control unchanged (658-717 ms).
  - Honest attribution of the spread: backend think time on Muse is
    known to vary widely (1-16 s across sessions), and the two slow
    runs fit that profile. A causal link with standby idle age was
    suspected (the outlier's standby had been idle ~2-3 min) but is
    unproven — the best run adopted a standby that had been idle for
    minutes. Either way the inheritance TTL (<30 min) and the
    websocket-alive guard bound the worst case; a stale standby
    degrades to the old cold path, never below it.
  - Guardrails (after adversarial code review): inherited session only
    if materialized <30 min ago and the websocket is alive; conversations
    that already have a session keep theirs; concurrent first requests
    of the same conversation never double-adopt (re-check under the
    init lock); the standby is not adoptable while its session is being
    materialized (`in_flight` held through `open_session`).
- **Shared token/vm_id cache**: every pooled connection reuses one
  `/api/session` + `/api/hatch/token` result for the token TTL (~25 min)
  instead of refetching per connection.
- **Parallel session-open × tool-registration**: `open_session` and
  `register-capabilities` (which is global, not per-session) run
  concurrently on new conversations, saving ~2 round-trips.
- **Idle close default raised** (`MUSE_IDLE_CLOSE=900`, was 300):
  a >5-minute pause no longer forces a full reconnect + re-subscribe +
  re-register on the next turn.
- **No fence hold in ToolCallFilter**: responses starting with ` ```
  stream immediately (the old 160-char hold delayed the first token of
  code-block answers by a whole generation stretch).

## Live dashboard

- `GET /live` — HTML dashboard, auto-refreshing every second.
- `GET /live/data` — the same data as JSON.

Both show in-flight and recent turns: phase
(`sent` / `thinking` / `streaming` / `tool_call` / `done` / `error`),
TTFT, SSE chunk count, characters streamed, the tool called (if any),
a tail of the streamed text, and any non-standard daemon events seen
during the turn. The event counters doubled as a protocol discovery
tool: during the think phase the daemon emits `agent.status`,
`task.status`, `message.user` and `sessions.updated` events that were
previously dropped silently.

Auth is the same API key as the rest of the gateway, passed either as
the `?key=` query parameter or in the `Authorization` header. The
dashboard is loopback-only, like the gateway itself.

## Reproducing the measurement

```bash
python scripts/bench_latency.py --rounds 5
```

The benchmark reports per-round TTFT, total time until `[DONE]`, and
SSE chunk counts, summarized as min/median/p95/max, plus an estimated
gateway overhead (TTFT minus the configured backend baseline).

Flags: `--rounds`, `--baseline`, `--url`, `--model`, `--prompt`,
`--max-tokens`, `--timeout`, `--key-file`. The API key comes from the
`MUSE_GATEWAY_KEY` environment variable or, failing that, the key file
(`--key-file`).

## What dominates

Backend think time dominates warm-turn latency and is not fixable
client-side. Gateway-side cold-start cost (connection AND session
setup) is now handled by the standby pre-warm; the residual
first-turn penalty (~2 s) is backend session warm-up on the Muse VM.
