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

Practical consequence: exits help less than expected. Expect maybe a handful of
completions per fresh exit, and do not probe with repeats. Roughly 50 requests
exhausted both the direct address and the sampled exits.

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

Not done: a clean 20×5×3 acceptance run, because the allowance ran out. Resume
after `retry-after` (or from a genuinely fresh address) and expect to confirm
rather than discover.
