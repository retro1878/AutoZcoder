# AutoZCoder v3.2.0.19 (`41f1254`) — Verification & Open Items Report

| Field | Value |
|---|---|
| Reviewer / Model | Gemini Helium (Medium) |
| Previous Verified Target | `v3.2.0.18` (commit `8370810`) |
| Current Verified Target | `v3.2.0.19` (commit `41f1254`, code fix `be322f8`; `HEAD` `2143edb` is a release-checklist doc commit) |
| Prior Reports | [gemini-helium-medium-perf-review-3.2.0.15.md](file:///c:/Users/softlight1878/Documents/sessions/gemini-helium-medium-perf-review-3.2.0.15.md), [gemini-helium-medium-perf-verify-3.2.0.17.md](file:///c:/Users/softlight1878/Documents/sessions/gemini-helium-medium-perf-verify-3.2.0.17.md), [gemini-helium-medium-perf-verify-3.2.0.18.md](file:///c:/Users/softlight1878/Documents/sessions/gemini-helium-medium-perf-verify-3.2.0.18.md) |
| Repository | `c:\Users\softlight1878\Documents\sessions\autozcoder-fork` |
| Working Tree | Clean (`git status --short` empty) |
| Test Run | `pytest tests/test_auth_and_complete.py tests/test_core_review_fixes.py tests/test_zcode_core.py -q` → **183 passed, 1 warning in 22.34s** |
| Mode | Read-only verification — zero repository files modified |

---

## 1. v3.2.0.19 Verification (`8370810..2143edb`)

**Status: Confirmed Fixed & Verified.**

Commit `be322f8` (`Release 3.2.0.19`) cleanly resolves the Anthropic error-path `usage` regression reported in v3.2.0.18:

| Check | Status | Line Reference | Detail |
|---|---|---|---|
| Usage tracked unconditionally on both dialects | **Confirmed** | `zcode_gateway/service.py:934`, `948` | `_note_native_usage(usage, handle.first)` and `_note_native_usage(usage, event)` now execute regardless of `dialect` |
| Redundant post-`finish()` usage overwrite removed | **Confirmed** | `zcode_gateway/service.py:956` | Removed `if accumulator is not None: usage = message["usage"]` |
| Failed Anthropic streams retain partial usage | **Confirmed** | `zcode_gateway/service.py:979`, `995` | Both `except UpstreamFailure` and `except (httpx.HTTPError, ValueError, KeyError)` now record partial `usage` (`input_tokens`/`output_tokens`) collected before failure |
| OpenAI/Responses still skip `MessageAccumulator` | **Confirmed** | `zcode_gateway/service.py:922` | `accumulator = MessageAccumulator() if dialect == 'anthropic' else None` unchanged |
| Tests | **Confirmed** | 3 suites | **183 passed, 1 warning in 22.34s** (`StarletteDeprecationWarning` for `httpx` in `TestClient`) |

---

## 2. Cumulative Status Across v3.2.0.15 → v3.2.0.19

| ID | Finding | Status at v3.2.0.19 | Shipped In |
|---|---|---|---|
| **F01** | `LiveResponsesStream` quadratic `O(N²)` tool-arg copy | **Fixed & Verified** | v3.2.0.16 (`2605317`) |
| **F02** | `Store._latency()` 3× sort / `analytics_overview()` multi-scan | **Partial** (`_latency` fixed; multi-scan open) | v3.2.0.17 (`6c7e9b3`) |
| **F03** | OpenAI non-stream unused SSE bytes / `MessageAccumulator` / `json.dumps` | **Fixed & Verified** (incl. Anthropic error-path usage) | v3.2.0.17 (`bf4d8ca`), v3.2.0.18 (`98a7826`), v3.2.0.19 (`be322f8`) |
| **F04** | `resolve_account_passwords()` redundant `folder.resolve()` / stat cache | **Partial** (`_snapshot_path_in` fixed; stat cache & `load_from_accounts_dir` open) | v3.2.0.17 (`d4e92b4`) |
| **F05** | `build_body()` `copy.deepcopy(payload['_anthropic'])` | **Open** | — |
| **F06** | `_split_sse_frames` 3× scans / `iter_sse_events` regex `.search()` | **Partial** (splitter fixed; `iter_sse_events` regex check open) | v3.2.0.17 (`18c292d`) |
| **F07** | `to_public()` dynamic `hashlib` + SHA-256 / repeated `time.time()` | **Partial** (fingerprint cached; repeated `time.time()` open) | v3.2.0.17 (`d4e92b4`) |
| **F08** | `PoolManager.acquire()` `O(N)` / `O(N log N)` under pool lock | **Deferred** (revisit if >500 accounts) | — |
| **F09** | Anthropic raw passthrough, single `reasoning` join, conditional `build_headers` | **Fixed & Verified** | v3.2.0.17 (`bf4d8ca`, `18c292d`) |
| **F10** | `SseFrameSplitter` general-path re-encode / dead `_FRAME_END_RE` | **Partial** (dead regex removed; general-path re-encode open) | v3.2.0.17 (`18c292d`) |

---

## 3. Detailed List of Remaining Open Items (Ranked by Impact)

Everything below remains unpatched in **v3.2.0.19 (`41f1254`)**. All baseline measurements come from our earlier profiling runs on the same machine (`profile_all.py` / `profile_deep.py` on v3.2.0.15 and `verify_v17.py` on v3.2.0.17); projected gains are explicitly marked **Estimated**.

### 1. F05 — `build_body()` Deep-Copies Entire Large Anthropic Prompts
- **Status:** Open (highest remaining event-loop impact)
- **Files & Lines:**
  - `zcode_gateway/zcode_protocol.py:142-144` (`body = copy.deepcopy(payload['_anthropic'])`)
  - `zcode_gateway/zcode_protocol.py:94-119` (`_annotate_messages`)
  - `zcode_gateway/zcode_protocol.py:210-212` (`copy.deepcopy(payload[key])`)
  - `zcode_gateway/zcode_protocol.py:62` (`copy.deepcopy(part)` in `content_blocks`)
- **Root Cause:** Every Anthropic request (and every retry/reopen) deep-copies the entire `_anthropic` dict—including immutable message strings and tool definitions—using recursive memo-tracked `copy.deepcopy`. In addition, `_annotate_messages()` allocates a fresh `blocks = []` list and reassigns `message['content'] = blocks` on every message even when no images are present.
- **Measured Evidence:**
  - Anthropic ~80k tok (600 msgs): **85.25 ms** (`copy.deepcopy`: 13.41 ms) | peak **0.71 MB**
  - Anthropic ~480k tok (600 msgs): **89.04 ms** uncached / **51.5 ms** `cProfile` (`copy.deepcopy`: **44.5 ms / 86.4%**, 63,120 calls per 10 requests; `_annotate_messages`: **6.7 ms / 13.0%**) | peak **0.71 MB**
  - Anthropic ~480k tok (1,200 msgs): **148.58 ms** (`copy.deepcopy`: 25.73 ms) | peak **1.39 MB**
  - OpenAI ~480k tok (600 str msgs): **46.70 ms** | peak **0.54 MB**
- **Estimated Gain:** **−70% to −85% CPU** (~51–149 ms → ~3–10 ms) and **~−50% peak allocation** on large Anthropic prompts.
- **Risk:** Low–Medium — must ensure no caller mutates `body['messages']` after `build_body()` returns (`UpstreamClient.send` only JSON-serializes `wire_body`; `ChatService._write_record` deep-copies on the worker thread when capture is enabled).
- **Proposed Fix:**
  1. Shallow-copy top-level `body = dict(payload['_anthropic'])` and `body['messages'] = list(body.get('messages') or [])`.
  2. In `_strip_image_blocks()` and `_annotate_messages()`, use copy-on-write: only clone a message dict (`{**message, 'content': new_blocks}`) and allocate `new_blocks` when actually stripping an image, inserting an `[Image: source: ...]` marker, or adding `cache_control` to the last block of `last_user`.
  3. Apply copy-on-write to `output_config` / `thinking` mutations.

---

### 2. F02 (Remainder) — `Store.analytics_overview()` & `summary()` Run Multiple Full-Window Scans
- **Status:** Open (`_latency()` itself is already fixed and **4.8× faster** as of v3.2.0.17)
- **Files & Lines:**
  - `zcode_gateway/store.py:283-347` (`Store.analytics_overview`)
  - `zcode_gateway/store.py:149-196` (`Store.summary`)
- **Root Cause:** Even with `_latency()` consolidated into one fetch+sort, `analytics_overview()` still runs **7 separate scans** of the same `[since, until)` window (`summary`, `previous`, `series`, `_latency`, `errors`, `by_model`, `by_account`, `by_key`), all serialized behind `self._read_lock`. Similarly, `summary()` executes 3 separate passes over the window.
- **Measured Evidence (200k synthetic rows):**
  - `analytics_overview('30d')`: **5,848.2 ms** at v3.2.0.17 (was 5,115.8 ms at v3.2.0.15; variance from unchanged multi-scan queries)
  - `analytics_overview('all')`: **6,956.3 ms** at v3.2.0.17 (down from 10,199.5 ms solely due to `_latency()`)
  - Individual query costs at 200k rows (from v3.2.0.15 `EXPLAIN QUERY PLAN`): `by_model(all)` **1,187.8 ms**, `by_account(all)` **1,192.4 ms**, `by_key(all)` **1,166.8 ms**, `summary(all)` **489.6 ms**, `series(30d)` **352.4 ms**, `errors(30d)` **250.8 ms**
- **Estimated Gain:** Consolidating dimensions into fewer scans cuts cold `overview('all')` from **~7.0 s → ~1.5–2.5 s**; adding a short-TTL cache (e.g. 10 s keyed by `(period, max_id)`) reduces repeated dashboard polls to **~0 ms**.
- **Risk:** Low–Medium — caching introduces bounded staleness (up to TTL seconds; bypass when explicit `now` is passed).
- **Proposed Fix:**
  1. Combine `summary` / `series` / `errors` / `by_model` / `by_account` / `by_key` into fewer scans (e.g. one fine-grained `GROUP BY model, account_id, client_key, status, error_code, bucket` rolled up in Python).
  2. Add a short-TTL in-memory cache (keyed by `(period, last_row_id)`) for `analytics_overview()` and `summary()`.

---

### 3. F04 (Remainder) — `accounts_dir.py` Has No Stat Cache; `load_from_accounts_dir()` Re-Locks Per File
- **Status:** Open (`resolve_account_passwords()` already skips redundant `folder.resolve()` via `_snapshot_path_in` as of v3.2.0.17)
- **Files & Lines:**
  - `zcode_gateway/accounts_dir.py:149-185` (`resolve_account_passwords`)
  - `zcode_gateway/accounts_dir.py:353-379` (`load_from_accounts_dir`)
- **Root Cause:**
  1. Every 6-second `GET /admin/accounts` poll still opens, reads, and regex-parses every `.txt` snapshot file even when nothing on disk changed (triggering OS/AV overhead on Windows).
  2. `load_from_accounts_dir()` still calls `parse_snapshot(path)` inside `with snapshot_transaction(folder) as folder:`, re-entering the directory lock and re-resolving both `folder` and `path` for every file.
- **Measured Evidence (200 snapshot files on Windows):**
  - `resolve_account_passwords` warm: **444.4 ms** at v3.2.0.17 (down from 594.0 ms at v3.2.0.15; **7,388.7 ms cold** on v3.2.0.15)
  - `load_from_accounts_dir`: **929.6 ms** (measured at v3.2.0.15, unchanged)
- **Estimated Gain:** `(st_mtime_ns, st_size)` stat cache drops steady-state `resolve_account_passwords()` from **444 ms → <10 ms** (**>40× faster**). Using `_snapshot_path_in` + `parse_snapshot_text()` in `load_from_accounts_dir()` saves **~200–300 ms** per reload.
- **Risk:** Low — symlink defence (`path.resolve().parent != resolved_folder or path.is_symlink()`) and basename validation remain on every scan; cache entries are strictly validated by `(st_mtime_ns, st_size)` and pruned on deletion.
- **Proposed Fix:**
  1. Cache `(owner, zcode_user_id, password, conflict)` per `(folder_key, filename)` keyed by `(st_mtime_ns, st_size)` under the existing directory lock.
  2. Update `load_from_accounts_dir()` to validate via `_snapshot_path_in(folder, path.name)` and read directly with `parse_snapshot_text(path.read_text(encoding="utf-8"))`.

---

### 4. F06 (Remainder) — `iter_sse_events()` Runs Regex `.search()` on Every Frame
- **Status:** Open (`_split_sse_frames` LF-only fast path is already fixed and **9× faster** on 8 KB chunks as of v3.2.0.17)
- **Files & Lines:**
  - `zcode_gateway/upstream.py:710` (`if _SSE_FRAME_SEP.search(chunk_text):`)
- **Root Cause:** `upstream_events()` already hands `iter_sse_events()` one complete frame at a time, yet `iter_sse_events()` runs a compiled regex `_SSE_FRAME_SEP.search(chunk_text)` on every single token frame.
- **Measured Evidence:**
  - `cProfile` (5× 2,608 events, v3.2.0.15): `re.Pattern.search` accounted for **0.142 s** out of **1.248 s** cumtime in `iter_sse_events`.
  - Isolated micro-benchmark (10k frames): regex `.search()` **20.61 ms** vs `'\n\n' in t or '\r\n\r\n' in t or '\r\r' in t` **6.96 ms** (**3.0× faster**).
- **Estimated Gain:** **~−10% of `iter_sse_events` CPU** on every streaming token.
- **Risk:** Low — exact same separator semantics for single-frame, multi-frame, CRLF, and bare-CR inputs.
- **Proposed Fix:** Replace `if _SSE_FRAME_SEP.search(chunk_text):` with `if '\n\n' in chunk_text or '\r\n\r\n' in chunk_text or '\r\r' in chunk_text:` (or pass a `single_frame=True` flag from `upstream_events()` to skip the check altogether).

---

### 5. F07 (Remainder) — `Account.to_public()` Repeated `time.time()` & Full Deque Copy
- **Status:** Open (token fingerprint caching is already fixed and cut `snapshot(detail=True)` **42.88 → 17.52 ms** as of v3.2.0.17)
- **Files & Lines:**
  - `zcode_gateway/pool.py:193-236` (`Account.to_public`)
  - `zcode_gateway/pool.py:1022-1049` (`PoolManager.snapshot`)
- **Root Cause:**
  1. `to_public()` calls `time.time()` roughly **27 times per account** (inside `expires_in`, `needs_refresh`, the `error_history` comprehension, `capped_models`, and `model_caps`).
  2. `list(self.error_history)[-20:]` copies up to 50 elements just to slice the last 20.
  3. `PoolManager.snapshot()` calls `a.is_ready()` twice per account without passing `now`.
- **Measured Evidence:**
  - Over 20× `snapshot(detail=True)` at 200 accounts (4,000 `to_public()` calls, v3.2.0.15): `time.time()` was called **108,020 times (0.114 s)**.
  - At v3.2.0.17 (with fingerprint caching): `snapshot(detail=True)` is **17.52 ms** (vs `detail=False` **1.49 ms**).
- **Estimated Gain:** **~−2 to −4 ms per poll** at 200 accounts.
- **Risk:** Low — identical output on a fixed clock (slightly more internally consistent because every field in one snapshot shares one `now`).
- **Proposed Fix:** Accept `now: float | None = None` in `to_public()`, compute `now = time.time()` once, pass it through `expires_in(now)` / `is_ready(now)`, and iterate `itertools.islice(self.error_history, max(0, len(self.error_history) - 20), None)`.

---

### 6. F10 (Remainder) — `SseFrameSplitter` General Path Re-Encodes Buffer to UTF-8
- **Status:** Open (dead `_FRAME_END_RE` in `service.py:102` was removed in v3.2.0.17)
- **Files & Lines:**
  - `zcode_gateway/frames.py:48-56` (`SseFrameSplitter.events`)
- **Root Cause:** When a chunk contains multiple frames, CRLF, or partial frames, `SseFrameSplitter.events()` decodes the whole `bytearray` to UTF-8, runs `_FRAME_END.finditer(text)`, calls `iter_sse_events(text[:end])`, and then **re-encodes `text[:end].encode("utf-8")`** purely to compute how many bytes to delete from `self._buf`.
- **Measured Evidence (v3.2.0.15):** General path on 8 KB chunks (2,605 events) took **114.42 ms** (fast path 1 frame/chunk: 149.24 ms).
- **Estimated Gain:** Small CPU & allocation reduction on multi-frame / CRLF chunks; removes duplicate frame-boundary logic.
- **Risk:** Low.
- **Proposed Fix:** Reuse `_split_sse_frames` directly on `self._buf` bytes to eliminate both `_FRAME_END` regex scanning and the extra `.encode("utf-8")`.

---

### 7. F08 — `PoolManager.acquire()` Linear Scan & Sort Under Pool Lock (Deferred)
- **Status:** Intentionally deferred (consistent with `docs/PERFORMANCE_REVIEW.md` §7)
- **Files & Lines:**
  - `zcode_gateway/pool.py:362-409` (`Router.candidates`, `Router.pick`)
  - `zcode_gateway/pool.py:611-654` (`PoolManager.acquire`)
- **Measured Evidence (v3.2.0.15, synthetic pool):**
  - 124 accounts: `least_in_flight` **2.167 ms** | `drain_first` **1.096 ms**
  - 200 accounts: `least_in_flight` **2.044 ms** | `drain_first` **1.766 ms**
  - 500 accounts: `least_in_flight` **3.823 ms** | `drain_first` **5.064 ms**
  - 1,000 accounts: `least_in_flight` **7.596 ms** | `drain_first` **12.191 ms**
- **Recommendation:** Leave alone while pool size stays well below ~500 accounts; `drain_first` tie stability is load-bearing for account rotation. Revisit only if pool size grows past ~500–1,000 accounts.

---

## 4. Suggested Next Batch (If Proceeding)

1. **F05** — Copy-on-write `build_body()` (biggest remaining request-path latency win on large prompts)
2. **F04 (remainder)** — Stat cache in `resolve_account_passwords()` + direct reads in `load_from_accounts_dir()`
3. **F02 (remainder)** — Short-TTL cache and/or consolidated scan for `analytics_overview()`
4. **F06 (remainder) + F07 (remainder) + F10 (remainder)** — Small, low-risk per-frame and `to_public()` polish
