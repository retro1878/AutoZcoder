# AutoZCoder — Gateway Performance Review (v3.2.0.10)

| Field | Value |
|---|---|
| Reviewed commit | `f0b4bfe` (3.2.0.10) |
| Review type | Profile first: CPU, latency, allocations, peak memory, leaks, then ranked findings |
| Findings | 9 ranked (plus one twin found during the work, one latent bug) |
| Shipped | 3.2.0.11 through 3.2.0.15, five releases, each byte-identical where the report says so |
| Deployed | Hetzner gateway, each release through the seven-gate checklist (`docs/guides/RELEASE.md`) |
| Production incidents | None. Two build-time faults were caught by gates before any swap (§6) |

## 1. Executive summary

Five performance passes had already landed before this review (3.2.0.5 to 3.2.0.9: the stream parser, dashboard polling, the pool and Kilo scans, non-stream decoding, long-running memory bounds). The remaining cost was not where the earlier passes had looked. It was in four places:

- a **quadratic string build** in the native message accumulator that made every long non-streaming answer cost seconds of event-loop time;
- a **latent crash** in the analytics report connection that silently 500-ed the dashboard panels once the usage ledger grew past about 60k rows (the live ledger had 83k);
- **per-frame waste** in the SSE parser that was roughly half the per-token cost of relaying a stream;
- the **dashboard's own polls**, which rebuilt and hashed 700 KB of per-account detail three times a minute for data the UI never read.

Everything measured below was measured on the gateway's own code driven by a fake upstream (the harness lives outside the repo), on Python 3.14.11 / SQLite 3.50.4, then confirmed against the live ledger where the finding depended on real data. Estimates are marked as such. No finding was accepted on reading alone.

The reply is unchanged everywhere the report claims it: every changed function has a golden-hash comparison on fixed inputs, and the full suite is green on every release (2,206 passed at 3.2.0.15; two PowerShell-fixture tests fail identically on the parent commit on a workstation without that PowerShell).

## 2. Findings at a glance

| ID | Finding | Where | Before → after (measured) | Shipped |
|---|---|---|---|---|
| P01 | Accumulator appends deltas to a string via a dict, quadratic | `zcode_protocol.py` `MessageAccumulator` | 32k text deltas 1,122 → **69 ms**; 32k tool-arg fragments 2,339 → **65 ms** | 3.2.0.11 |
| P02 | Dashboard polls rebuild ~700 KB of detail they never read | `pool.py` `to_public`, `api_admin.py`, dashboard JS | `/admin/pool/state` polls 717 KB / 44 ms → **194 B / 9 ms** | 3.2.0.12 |
| P03 | Account-password scan resolves every path three times | `accounts_dir.py` `resolve_account_passwords` | 200-file scan 640 → **320 ms** (every 6 s) | 3.2.0.11 |
| P04 | SSE parser re-splits frames and lines with regexes; splitter searches twice | `upstream.py`, `service.py` | per-token CPU **−28 %** (8 KB chunks) to **−50 %** (one frame per chunk) | 3.2.0.11 |
| P05 | Non-stream path encodes, decodes and re-encodes the answer | `service.py` `complete()` | 32k deltas 3,605 → **2,622 ms**; now within 4 % of streaming (was 1.5×) | 3.2.0.14 |
| P06 | Analytics reports crash at scale, and bucket in Python | `store.py` | `SQLITE_CANTOPEN` at 60k rows fixed; `hourly_series` 3,420 → **193 ms** at 200k rows | 3.2.0.12 |
| P07 | Capture deep-copies the request on the event loop | `service.py` `_record()` | 57.6 → **0.30 ms** on the loop per request (capture on) | 3.2.0.14 |
| P08 | `pool.acquire` is O(N) under the pool lock | `pool.py` | 0.5 ms at 124 accounts | **left** (§7) |
| P09 | Minor: body re-validation, JSON encoder, log buffer | several | body intake 70.2 → **59.9 ms** at 500k tokens | 3.2.0.15 (body only) |
| P01b | Twin of P01 in the Chat aggregator | `aggregate.py` `ChatStreamState` | 16k tool-arg fragments 528 → **61 ms** | 3.2.0.14 |

## 3. How it was measured

The harness drives the real `ChatService`, `Store` and FastAPI app against a fake upstream that emits SSE frames in network-sized chunks, so the hot loop is production code. Tools: `cProfile` per stage, micro-benchmarks for each suspected cost, `tracemalloc` for peak allocation, RSS and GC-object counts over 620 requests for leaks, and the full ASGI app with a 200-account pool for the dashboard endpoints.

One result worth recording as method: the first leak run showed ~1,800 objects retained per 100 requests and a 6× slowdown. Walking the referrers showed the retainer was the **harness's own fake upstream**, which recorded every request. With that fixed, the request path is flat: RSS 49.6 MB and object counts ±100 across 400 requests. No leak was found in the request path, the dashboard polls, the notification center, the rate limiter or the pool. A profile that finds a leak should have to name the container that holds it before anyone believes it.

The request path is I/O-bound until roughly 800 events per second: 16 concurrent streams cost the same per-stream time as one. The per-event CPU is what matters under load, which is why P04 and P05 were worth more than their per-request numbers suggest.

## 4. The request path

### P01 — A long non-streaming answer was quadratic

`MessageAccumulator.feed` appended each delta with `block[key] = block.get(key, '') + delta`, and the same for tool-argument fragments. Reading through a dict and storing back defeats CPython's in-place concat optimisation, so each delta copied everything before it.

| text deltas | feed+finish, before | after |
|---|---|---|
| 2,000 | 10.7 ms | 4.0 ms |
| 8,000 | 99 ms | 17 ms |
| 32,000 | 1,122 ms | 69 ms |

Tool-argument fragments: 32,000 cost 2,339 ms; a list plus one join costs 3 ms. Deltas are now collected per block in a list and joined once in `finish()`, which is the only reader. Output is byte-identical on a golden that includes the `max_tokens` truncated-tool branch and the `JSONDecodeError` branch. The Anthropic `/v1/messages` route and `/v1/responses` non-stream go through the same accumulator.

### P01b — The same shape in the Chat aggregator, and why the obvious fix does not work

`ChatStreamState.feed` did `slot["function"]["arguments"] += args`: 16,000 fragments cost 528 ms. The difference from P01 is that the live Responses relay reads that string **mid-stream** on every event, slicing off the new suffix by length. So the string has to stay current after every append, and that was measured before choosing a fix:

| pattern, 16k fragments | cost |
|---|---|
| dict-nested `+=` (current) | 517 ms |
| attribute `+=` on a `__slots__` object | 1,051 ms |
| parts list, re-joined after every event | 3,286 ms |

A string that stays current after every append is quadratic however it is stored on 3.14, and re-joining per event is six times worse. The only linear design is to stop reading the accumulated string mid-stream: the state keeps fragments and joins once in `completion()`, and the relay emits the fragments received since its last delta. The relay's output is identical line for line on a 1,500-text / 3,000-fragment stream (13,534 lines).

### P04 — The stream parser did each frame's work twice

The reader had already split the upstream bytes into frames, yet `iter_sse_events` split each frame again on the separator regex (always one element), then split its lines with a second regex and built a list per line. The splitter itself searched for a separator exactly twice per frame, the second a guaranteed miss that rescanned the rest (5,216 searches for 2,608 frames). A frame is now re-split only when a separator is present; lines split on LF with a trailing CR trimmed (a bare-CR stream keeps the regex, so wire behaviour is unchanged); the splitter locates the three separators with `bytes.find` and stops once fewer than two bytes remain.

| 2,608-event answer | before | after |
|---|---|---|
| OpenAI, one frame per chunk | 344 ms CPU | 172 ms |
| OpenAI, 8 KB chunks | 281 ms | 203 ms |
| Anthropic, one frame per chunk | 266 ms | 141 ms |
| non-stream Chat | 438 ms | 281 ms |

Equivalent on 20 edge cases (CRLF, multi-line `data:`, `[DONE]`, empty, malformed) fed in four chunkings, and 500 real frames.

### P05 — The non-stream path decoded the answer twice

`complete()` built every chat chunk with `sse_frame`, joined them into `raw`, then called `aggregate_openai_stream(raw)`, which split and `json.loads`-ed all of it again (5,211 decoder calls for 2,608 events), and the route serialised a third time. A `ChatStreamState` is now fed the chunks as the translator produces them and its `completion()` is the result; `raw` is still built for the capture and the Anthropic route.

| deltas | stream | complete, before | complete, after |
|---|---|---|---|
| 2,000 | 149 ms | 253 ms | 197 ms |
| 8,000 | 661 ms | 917 ms | 729 ms |
| 32,000 | 2,516 ms | 3,605 ms | 2,622 ms |

Output hashes match the 3.2.0.11 golden for both dialects.

### P07 — The capture copied the request on the event loop

`_record()` deep-copied the request body before handing the capture record to the executor thread; the comment said the I/O was off the loop, and only the write was. 58 ms on the loop per request for a 600-message body with capture on (off by default). Nothing mutates the request after it is sent, so the worker thread owns the copy now: 0.3 ms. The capture file still receives the whole request.

### P09 — Body re-validation

The five inference routes declared `Body(dict)`; FastAPI parsed the JSON and pydantic then re-validated the whole object. On this installation the average prompt is 77k tokens and the largest 492k, and the second pass cost 13 ms at the average and 38 ms at the top. The routes take the body from a shared `json_body` dependency that reads it once: a 500k-token request 70.2 → 59.9 ms. What that gives up is FastAPI's generic 422 on a malformed body, which the OpenAI SDK surfaces as an opaque `UnprocessableEntityError`; a body that is not JSON, or not an object, is now the caller's own `400 invalid_request_error` in their dialect, pinned by nine tests (three routes × three shapes).

## 5. The dashboard

### P02 — Polls that carried data nobody read

`/admin/pool/state` and `/admin/accounts` each returned ~700 KB and took 41–51 ms of event loop at 200 accounts. The chips poll the former every 10 s and the Accounts view polls it every 6 s **and** fetches the latter, so roughly 14 % of the event loop went to idle dashboard polling, competing with token streams. Both JS callers read only `ready`, `accounts`, `by_state` and `strategy`. The route now takes `?detail=false` (default unchanged for the Tk client and scripts): 194 B and 9 ms. Within `to_public`, the `error_history` list comprehension rounded 20 timestamps per account per poll (a third of the function); entries are rounded when recorded instead. `to_public` output is byte-identical on a fixed clock.

### P03 — The password scan resolved every path three times

`resolve_account_passwords`, called on every `/admin/accounts` poll, handed each already-validated path to `parse_snapshot`, which re-entered the directory transaction and resolved the folder and file again: 3.2 ms per account (`Path.resolve()` is 0.43 ms per call here), 640 ms for 200 accounts. It reads the validated path directly now: 320 ms. The path validation itself (`snapshot_path`, the symlink defence) is unchanged.

### P06 — The analytics reports crashed at scale, and bucketed in Python

The report connection is opened `PRAGMA query_only=ON`. A query-only SQLite connection cannot create the temp file a large sort spills to, so once a window's sort exceeded the 2 MB page cache, `by_client_key` and the 30-day and all-time overview raised `SQLITE_CANTOPEN` (reproduced at 60k rows; the live ledger had 83k, so those panels were already 500-ing). The report connection now keeps sorts in memory and has a 64 MB cache. A regression test loads 60k rows and runs every report; it fails with the exact error on the previous code.

Separately, `hourly_series` and `daily_buckets` fetched every row of the window and bucketed it in Python. SQLite groups by the same local-time label the loop built (`strftime` with `'localtime'`, so a DST zone keeps its labels): at 200k rows, `hourly_series` 3,420 → 193 ms, `daily_buckets` 3,871 → 1,964 ms, `summary` 3,761 → 662 ms. All 13 reports hash identically on a frozen 60k-row ledger.

## 6. What the deploys taught

- **Stale bytecode rode along with the rsync.** The first 3.2.0.12 build produced a 3.2.0.11 binary: the assemble step's `rsync -a` copied the previous build's `__pycache__`, and the overlay tar carried epoch timestamps, so the copied .pyc was newer than its .py. Caught by the pre-deploy probe before any swap. The assemble now excludes `__pycache__`; the probe (`scripts/smoke/predeploy.py`) is a tracked script that checks the reported version **and** build stamp.
- **A leftover probe answered on the probe port.** A 3.2.0.11 probe process still listening on 18499 served three 3.2.0.12 probe runs, each of which then "failed" its version check. Check the port first.
- **Never `pkill -f <script>` from the SSH command that names the script**; the pattern matches that command's own shell.
- **The deploy gate aborts before any change when a signup worker is running**, and workers start between polls; wait for the window instead of racing it.
- Two tests read the usage ledger right after `complete()` returned, before the off-loop write landed, and only passed on timing. They drain pending records first now.

## 7. Deliberately left, with the reason

| item | measured on the live box | why not |
|---|---|---|
| P08 `pool.acquire` O(N) | 0.5 ms at 124 accounts | needs ~1,000+ to matter; the `drain_first` sort's tie stability is load-bearing for account rotation, and an index that reordered equal-quota accounts would change rotation silently. Routing code is byte-identical to the reviewed commit (verified by AST). |
| `daily_buckets` | 684 ms at 85k rows | off the loop, polled every 15 s; the fast fix (epoch buckets) changes which bucket a request lands in for an hour twice a year |
| `orjson` | ~1 % of stream CPU | a native dependency in the PyInstaller build for almost nothing |
| `LogBuffer.tail` | negligible | — |

Revisit the first two if the pool passes ~1,000 accounts or the ledger ~300k rows.

## 8. Evidence

| claim | how it was checked |
|---|---|
| P01 output unchanged | golden hashes, 7 cases incl. truncated-tool and JSONDecodeError branches, before/after on a stashed tree |
| P01b relay unchanged | 13,534 output lines diffed, volatile ids normalised; aggregated completion identical |
| P04 parser unchanged | 20 edge cases × 4 chunkings + 500 real frames, hashes identical |
| P05 output unchanged | `complete()` raw and chat hashes identical to the 3.2.0.11 golden |
| P02 `to_public` unchanged | 50 accounts × 20 history entries, byte-identical on a fixed clock |
| P06 reports unchanged | 13 reports hashed on a frozen 60k-row ledger; CANTOPEN reproduced on old code |
| P07 capture intact | capture file receives the full 601-message body |
| P09 behaviour | 9 tests: 3 routes × {not JSON, not an object, empty} → dialect 400 |
| no leak | RSS and GC objects over 620 requests, flat; referrer walk named the harness as the only retainer |
| suite | 2,206 passed at 3.2.0.15 (+2 pre-existing PowerShell-fixture failures on a workstation) |

The profiling harness is `Documents/sessions/_azc_perf/` on the operator's workstation (not in the repo); the release procedure is `docs/guides/RELEASE.md`.
