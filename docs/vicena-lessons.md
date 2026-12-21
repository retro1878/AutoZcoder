# Vicena gateway — what transfers to our OpenCode code

**Verdict: one pattern is worth taking (upstream cancellation on disconnect), one is a useful cross-check (per-cause cooldown), and the core architecture should *not* be copied.**

Source read in full: `D:\Hamzah's Space\Anti-censorship tools\Vicena\Vicena OpenAI Compatible` — `client.py`, `config.py`, `tool_parser.py`, `prompt_formatter.py`, `sessions.py`, `tokens.py`, and the turn loop in `server.py` (~1,100 of 4,490 lines; `dashboard.html`, `tests/` and the admin routes were not read). Compared against our `zcode_gateway/opencode.py`, `opencode_shim.py`, `api_openai.py`, `service.py`, `aggregate.py`.

## 1. What Vicena is, and why it is a different problem

Vicena is a local proxy for **one** upstream that has **no tool-calling API**. It turns every OpenAI request into a text prompt, injects a `<tool_call>` protocol into the system message, and parses the model's *text output* back into structured tool calls. It also reuses the upstream's own chat sessions by sending only the conversation delta.

Our OpenCode module talks to an upstream that **has native tool calling** and is **stateless**. So the two biggest parts of Vicena — prompt-injected tools and session-prefix reuse — solve problems we do not have.

## 2. Take this: cancel the upstream when the client hangs up

**Where:** Vicena `server.py:559–565`.

```python
except asyncio.CancelledError:
    # Shield stop_chat from the current task's cancellation so orphaned jobs get stopped upstream
    try:
        await asyncio.shield(client.stop_chat(token, chat_id))
    except (asyncio.CancelledError, Exception):
        pass
    raise
```

**Why it applies to us.** Our OpenCode path reads the whole upstream body *inside the shim* and only then starts the SSE response:

- `opencode.py:408` `post()` → `opencode_shim.py:73` → Bun reads to completion → returns one string
- `api_openai.py:138` then replays that string through `sse_frames(text)`

If the client disconnects while Bun is still reading, nothing cancels the upstream request. It runs to the end. On an allowance that is **per address** and refills slowly, that is a real cost: a full answer generated and paid for, delivered to nobody.

**Built** (commit after this doc). Two parts, both small:

1. In `_opencode_chat`, pass `request.is_disconnected` down and race the shim `post()` against a disconnect poller; on disconnect, kill the Bun child (the shim already owns the process).
2. Record a disconnect as a **separate ledger kind** (`"client_cancel"`) so the recent-requests panel shows it as "wasted" rather than as a success or an upstream failure.

**Not copying:** the `asyncio.shield` itself. Vicena needs it because it must make a *second HTTP call* (`stop_chat`) after cancellation. We only need to terminate a local child process, which does not need shielding.

**What the build taught.** The shim is *one long-lived Bun child shared by every request*, so killing the process on disconnect would abort every queued request behind it. The unit of cancellation is the single in-flight fetch: the `.mjs` now accepts `{"abort": id}`, keeps draining stdin while a request is in flight, and aborts through an `AbortController`. Three Bun-backed tests run the real shim against a stalled local server (skipped where Bun is absent, so a skip is honest).

## 3. Cross-check this: cooldowns keyed by cause

**Where:** Vicena `tokens.py:458–510` (`mark_failure`).

Vicena gives each failure its own cooldown and refuses to cool down on errors that are not the token's fault:

| Cause | Action |
|---|---|
| 401 | token dead, permanent |
| 403 + `plan_required` | **no cooldown** — the model is restricted, the token is fine |
| 402 / quota words | long cooldown |
| 429 | short cooldown |
| 5xx | very short cooldown |
| success after an `http_*` error | clears that cooldown |

**What we already do right:** `opencode.note_limit()` honours the server's `retry-after`, and `note_down()` is a short spend. Good.

**Built.** We treated *every* `FreeUsageLimitError` identically. That is correct for the allowance layer, but the same 429 also answers the **likeness** and **TLS** refusals — and those are *not* per-address. A body-shape regression would have spent every exit for ~1 h when the exits were fine and the request was wrong.

**What the build taught.** A guard that decides on the Nth refusal is one request too late: by then N−1 exits are already parked. So a refusal is now **held**, not spent: it sits in `_pending` until either the other exits stay quiet for a minute (then it was a real spent address and commits) or every exit refuses within one minute (a shape fault — the holds are released, nothing is spent, one bell). A single exit has nothing to compare against and spends immediately. The route already reads `limited()` before every request, which is where expired holds settle; no timer was added.

Ten unit tests cover: the fault, the held-then-committed path, success committing holds, refusals from different minutes not adding up, one bell per fault, recovery, the single-exit case, the all-spent bell still firing, and direct mode untouched.

## 4. Do not copy: the rest

| Vicena pattern | Why not |
|---|---|
| `<tool_call>` text protocol + `StreamingOutputParser` | Our upstream has native `tools`; `aggregate.py` already merges streamed `tool_calls` by index. The parser is well built (chunk-boundary-safe, partial-tag hold-back) but solves a problem we don't have. |
| Prefix-hash session reuse (`sessions.py`) | OpenCode's inference endpoint is stateless; there is no server-side chat to send a delta to. |
| Prompt-cached chats | Stores the user's prompts on a third party's server by default. Not a property to want. |
| `FALLBACK_MODELS` hard-coded catalog | Ours reads the live catalog with a TTL and filters by cost. Theirs is a snapshot of one model. |
| Config via 30 environment variables | Ours is a typed Pydantic config with a settings UI. |

The parser and session code are good engineering for *their* constraints. Reusing either would add code we'd have to read and maintain for behaviour we already have.

## 5. Things in Vicena that are worse than ours — keep ours

Not for copying, but so nobody "fixes" ours in their direction later:

1. **Admin API with no auth by default.** `GATEWAY_API=""` means import/delete/stop-all are open to any website via `allow_origins=["*"]` + credentials. Ours fails closed and is same-origin only.
2. **Chrome user-agent spoof.** Ours sends the client's real identity.
3. **Image/audio replaced with text placeholders, silently.** Ours (after F04) returns 400 instead.
4. **Failure in a 1,700-line route module.** Everything lives in `create_app`. Ours separates `opencode.py` (provider) from `api_openai.py` (route).

## 6. Summary

| # | Lesson | Action | Size |
|---|---|---|---|
| 1 | Cancel upstream on client disconnect | **Built** — saves allowance on every abandoned stream | shim abort + `client_cancel` row; 4 tests |
| 2 | Per-cause cooldowns | **Built** — held refusals, shape-fault bell, no exit spend | 10 tests |
| 3 | Text-protocol tool calling, session reuse | **Skip** — solves problems we don't have | 0 |

**Next move:** commit is on `opencode`; deploy stays a separate decision.
