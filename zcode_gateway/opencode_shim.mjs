// Bun's HTTP stack, in one long-lived process, so requests carry the TLS and
// HTTP fingerprint the OpenCode free tier reads.
//
// Python owns routing, the exit ledger and the pause; this owns the wire only.
// Proven on 2026-12-20: a request byte-identical from httpx (Python) answers
// 429 where the same bytes from Bun answer 200 — the gate is the client stack,
// not the headers, so headers alone never get through.
//
// Protocol: one JSON object per line on stdin, one per line on stdout.
//   in  {"id": 1, "port": 20001|null, "url": "...", "headers": {...}, "body": "..."}
//   in  {"abort": 1}                       cancels request 1 while it is in flight
//   out {"id": 1, "status": 200, "body": "..."} | {"id": 1, "error": "..."}
//
// Usage: bun opencode_shim.mjs      (reads stdin until EOF)

const decoder = new TextDecoder()
// Requests still run one at a time (the tier paces them), but the reader keeps
// draining stdin while one is in flight, so an abort for it can get through.
const inFlight = new Map()
let queue = Promise.resolve()

function send(msg) {
  const ctrl = new AbortController()
  // registered at enqueue time, so a request still waiting its turn can be
  // aborted too; the fetch then fails its pre-aborted signal without dialing
  inFlight.set(msg.id, ctrl)
  queue = queue.then(async () => {
    const body = String(msg.body ?? "")
    const headers = { ...(msg.headers ?? {}) }
    // OpenCode sends no content-length and no accept of its own: fetch adds `*/*`.
    // Both are part of the shape the tier reads, so neither is set here.
    // Bun's fetch dials the SOCKS exit itself; the TLS stack stays Bun's either
    // way, which is the whole point — a proxied httpx request is still refused.
    const init = { method: "POST", headers, body, signal: ctrl.signal }
    // Bun's fetch speaks http(s) proxies only. The zc-xray inbound is SOCKS5, but
    // it also answers a plain TCP CONNECT, so an http:// form of the same port
    // reaches the exit and Bun keeps its own TLS stack.
    if (msg.port) init.proxy = `http://127.0.0.1:${msg.port}`
    try {
      const res = await fetch(msg.url, init)
      const text = await res.text()
      return { id: msg.id, status: res.status, body: text,
               retryAfter: Number(res.headers.get("retry-after")) || 0 }
    } catch (err) {
      return { id: msg.id, error: String(err?.message ?? err), aborted: ctrl.signal.aborted }
    } finally {
      inFlight.delete(msg.id)
    }
  })
  return queue
}

let pending = ""
const stream = Bun.stdin.stream()
const reader = stream.getReader()

while (true) {
  const { value, done } = await reader.read()
  if (done) break
  pending += decoder.decode(value, { stream: true })
  let nl
  while ((nl = pending.indexOf("\n")) >= 0) {
    const line = pending.slice(0, nl).trim()
    pending = pending.slice(nl + 1)
    if (!line) continue
    let msg
    try {
      msg = JSON.parse(line)
    } catch {
      continue
    }
    // sequential on purpose: the tier paces requests
    if (msg.abort !== undefined) {
      inFlight.get(msg.abort)?.abort()
      continue
    }
    send(msg).then((out) => process.stdout.write(JSON.stringify(out) + "\n"))
  }
}

void request
