// Two probes, one request each: does a fresh exit serve, and does a fresh
// project id change anything on the same address?
import { randomBytes } from "node:crypto"

const BASE = "https://opencode.ai/inference/v1"
const BODY = JSON.stringify({ model: "nemotron-3.5-lightning-free",
                              messages: [{ role: "user", content: "Say OK." }] })

function headers(project) {
  const ses = "ses_" + randomBytes(14).toString("hex").slice(0, 26)
  return {
    authorization: "Bearer public",
    "content-type": "application/json",
    "user-agent": "opencode/latest/2.6.5/cli",
    "x-opencode-client": "cli",
    "x-opencode-project": project,
    "x-opencode-session": ses,
    "x-opencode-session-id": ses,
    "x-session-affinity": ses,
    "x-session-id": ses,
  }
}

async function probe(label, project, proxy) {
  const init = { method: "POST", headers: headers(project), body: BODY }
  if (proxy) init.proxy = proxy
  try {
    const r = await fetch(`${BASE}/chat/completions`, init)
    console.log(label, r.status, "retry-after", r.headers.get("retry-after"),
                (await r.text()).slice(0, 40).replace(/\n/g, " "))
  } catch (e) {
    console.log(label, "ERR", String(e?.message ?? e).slice(0, 50))
  }
}

const shared = "cd31f2124f23b5c0556ebda23ab6bff6bdc91712"
const fresh = randomBytes(20).toString("hex")

await probe("fresh-exit/shared-project", shared, "http://127.0.0.1:20140")
await probe("direct/fresh-project", fresh, null)
