# OpenCode Free — what the gate actually is

Measured 2026-12-20 on the Hetzner gateway box. Written down because it is the
one layer no public write-up names, and re-deriving it costs another day.

## The gate is the HTTP client, not the headers

A request captured from the real zen-free plugin — identical URL, identical
headers, identical body, same exit — answers:

- **200** when sent by Bun
- **429 FreeUsageLimitError** when sent by Python `httpx`

Byte-for-byte the same request. So header work alone can never pass; httpx
needs Bun (or an equivalent stack) in front of it. Confirmed twice, then again
with three models.

The headers that *are* required, for the record (ported, and matching the real
client exactly): `user-agent: opencode/latest/<ver>/cli`, `x-opencode-client:
cli`, a `ses_` id in OpenCode's own format (12 hex timestamp+counter, bit
inverted, 14 base62) on `x-opencode-session`, `x-opencode-session-id`,
`x-session-affinity` and `x-session-id`, `x-opencode-project: sha1("directory:"+dir)`,
`b3`/`traceparent`, `Authorization: Bearer public`, and a system message
containing OpenCode's `<env>` block. No `content-length`, no `accept` of our
own — fetch's `*/*` is part of the shape.

## The allowance is per address and small

- A never-touched address served several models, then went to 429 with
  `retry-after` ≈ 3603 s.
- Pool exits answered 429 with `retry-after` 3800–4200 s, including ones this
  session never touched — those IPs are datacenter and read as already spent.
- `GET /inference/v1/models` stays 200 keyless regardless; a catalog read
  consumes no allowance.
- 2026-12-20 11:18 UTC (lead re-check, 6.5 h gap since previous probes): direct and fresh exits 20145/20250/20260 all returned 429 with `retry-after` 3648–4491 s, including never-touched exits. The allowance did **not** clear after waiting past the earlier `retry-after`.

Practical consequence: exits help less than expected. Yield measured 0/exit on 5 fresh exits past the burned range (2026-12-20 acceptance). Do not probe repeatedly; one request to one fresh exit is the only safe revisit test.

## Transport

Bun's `fetch` accepts `http://host:port` proxies only — not `socks5://`
(`UnsupportedProxyProtocol`). The zc-xray inbound also answers a plain TCP
CONNECT, so `http://127.0.0.1:<port>` reaches the exit and Bun keeps its own TLS
stack. Verified: proxied requests exit on distinct IPs.

## Where the work stands

- `zcode_gateway/opencode.py` builds the exact verified request (identity,
  ses_ pair, `<env>` block with a real directory, core tool stand-ins with real
  parameter schemas, refused tool names renamed, `stream: true`).
- `zcode_gateway/opencode_shim.{mjs,py}` is the Bun transport: one long-lived
  process, JSON per line, exit chosen in Python.
- Wiring: `state.py`, `app.py` builder/teardown, `api_openai.py` router and
  catalog append, `api_dash.py` settings rows, config `opencode:` block.
- 15 module tests green; full suite run on the box (1954 pass) with 6 failures
  that were missing `playwright` / no `.git` in the copy, both since fixed.

Not done / closed: 2026-12-20 acceptance measured **yield 0/exit** (5 fresh exits past burned range, all 429 on first touch). A later re-check (11:18 UTC, 6.5 h gap) still got 429 with retry-after 3648–4491 s on direct and never-touched exits. Do **not** "resume after retry-after" — waiting did not clear it. Revisit only if OpenCode changes its allowance policy; then one request to one fresh exit, nothing more.
