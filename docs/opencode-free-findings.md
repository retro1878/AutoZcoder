# OpenCode Free — what the gate actually is

Measured 2026-12-20 on the Hetzner gateway box and on a Windows desktop, with
the real OpenCode Desktop client 2.6.6 and with the gateway's own module.
Written down because no public write-up names these layers, and re-deriving
them cost a day and ~200 requests — including four wrong intermediate
conclusions, each from testing with a request that was not OpenCode-like.

There are **three** gates. All three answer the same `429 FreeUsageLimitError`,
which is why the error name tells you nothing about which one refused.

## 1. The body must look like OpenCode's

The server scores the request for OpenCode-likeness. Measured on one exit, in
one minute, same client: the module's request with five stand-in tools and a
one-line `<env>` block → **429**; the desktop client's real body → **200**,
three times, gzipped and plain, `cli` and `desktop` alike.

What the real body carries (captured from the desktop, kept verbatim in
`zcode_gateway/opencode_assets/`):

- OpenCode's own system prompt, ~18.5 KB (`opencode_system.md`).
- Its **12 real tool schemas** with full parameter definitions — `edit`,
  `glob`, `grep`, `question`, `read`, `shell`, `skill`, `subagent`, `webfetch`,
  `websearch`, `write`, `execute` (`opencode_tools.json`).
- The `<env>` block in the desktop's exact form: the tag closes after
  `Platform`, and the "Prefer /tmp/opencode…" line and the worktree note sit
  **outside** it.
- `stream: true`, `stream_options.include_usage`, `max_completion_tokens: 32000`.

The agent's own tools are renamed and sent **beside** the twelve, never instead.

## 2. The TLS hello must be Bun's

A request byte-identical in URL, headers and body answers **200** from Bun and
**429** from Python `httpx`, `curl`, and `curl_cffi` with a Chrome profile.
Differential from `tlsprobe-REPORT.md`: Bun on HTTP/1.1 → 200; `curl --http1.1`
with the same headers → 429; `curl` on h2 → 429. HTTP version is irrelevant; the
ClientHello is the gate. Bun's JA3 is `98f7ade2…` (BoringSSL, 17 ciphers, ALPN
`http/1.1`); every OpenSSL-family hello fails.

Consequences: the Bun shim (`opencode_shim.{mjs,py}`) is mandatory, and **no
MITM proxy can be used against this provider** — mitmproxy re-originates with
an OpenSSL hello and is refused, which makes a capture look like a failure.

## 3. The allowance is per address — and nearly every shared one is closed

With gates 1 and 2 passed, the only variable left is the source address:

| Address | Result |
|---|---|
| `167.235.243.103` — Hetzner direct | **200**, reliably, all day |
| `179.61.221.51` — one Happ egress, one hour | **200** × 3 |
| 14 scraped-pool exits via the shim, incl. 6 with AbuseIPDB 0/0 and a consumer ISP | 429 |
| ~12 of the same exits, from the desktop PC, with the real desktop client | 429 |
| 18 Psiphon egress IPs across every region | 429 |
| same exits over SOCKS and over a true xray HTTP inbound | 429, identical |

Reputation, ISP class and transport are irrelevant to this layer. Public exits
rotate their egress (Happ presented three different IPs in one day; Psiphon
re-assigns per connection), so "Psiphon works" was one open IP, not a network.
Observed hit rate on shared addresses: **0 of 32+**, confirmed by two clients
and two operators.

Why those addresses are refused is not knowable from outside — shared public
lists spent from OpenCode's view, or a feed AbuseIPDB does not mirror. It does
not change the decision: **serve direct from the gateway's own address;
rotation is a lottery and defaults to off.**

## Transport note

Bun's `fetch` accepts only `http://` proxies, not `socks5://`. The zc-xray
inbounds answer a plain CONNECT, so `http://127.0.0.1:<port>` reaches an exit
with Bun's TLS intact — this is how the exit tests above were run, and the
scratch-instance test proved the socks/http choice makes no difference.

## Two rules this day paid for

1. When a gate refuses, replay a **known-good** request byte-for-byte from the
   same client before varying anything else.
2. Never conclude from a single address when the variable is per-address.

## Where the code stands

`opencode.py` sends the real body over the Bun shim; `rotate_exits` defaults to
`false`; 24 tests. Re-capture the assets if OpenCode changes its prompt or
tools — the likeness score will drop and the 429s return. Method: capture
passively or at the app layer; never through a MITM proxy.
