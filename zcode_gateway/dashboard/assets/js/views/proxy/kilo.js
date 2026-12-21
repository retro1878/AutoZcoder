// Kilo Free: the anonymous second provider — model health, exits, a test button.
// Sits on the Proxy page under the scraped-pool cards. Hidden while Kilo is off.

import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { toast } from "../../core/toast.js";
import { card, button, badge, metric } from "../../core/ui.js";
import { relative, parseTime } from "../../core/format.js";

export function createKiloCard() {
  const body = el("div", { class: "stack--tight" });
  const status = el("span", { class: "muted text-xs", role: "status" });
  const node = card({
    title: "Kilo Free",
    desc: "Anonymous free models reached through the zc-xray exits. Ask for them by name (kilo/…) or put kilo/free last in the fallback chain.",
    body: [body],
  });
  node.hidden = true;
  const test = button({ label: "Test Kilo", icon: "bolt", size: "sm", onClick: async () => {
    test.disabled = true;
    try {
      const r = await api.post("/admin/dash/kilo/test");
      if (r?.error) { toast("Kilo: " + r.error.message, "err"); return; }
      // the answer text is the model's business; what the operator wants to
      // know is that a request went out through an exit and came back
      const st = await api.get("/admin/dash/kilo");
      const last = (st.recent || []).slice(-1)[0] || {};
      toast("Kilo OK · " + (r.model || "free") + " · exit " + (last.exit || "?") + " · " + (last.ms || "?") + " ms", "ok", 6000);
    } catch (e) { toast(e.message, "err"); }
    finally { test.disabled = false; await refresh(); }
  } });

  function paint(d) {
    // a toggle awaiting its restart stays visible so the badge below can be read
    node.hidden = !d?.enabled && !d?.restart_pending;
    if (node.hidden) return;
    const ex = d.exits || {};
    const limited = d.limited_for_s || 0;
    fill(body, [
      el("div", { class: "row row--tight" }, [
        badge(d.rotate ? "exits: rotating" : "exits: off", d.rotate ? "ok" : "warn"),
        // the provider is built once at startup: a saved toggle is not the
        // running one until the gateway restarts, and the card must say so
        d.restart_pending ? badge("restart needed: saved settings are not running yet", "warn") : null,
        limited ? badge("all exits spent · retry in " + Math.ceil(limited / 60) + " min", "err")
                : badge("serving", "ok"),
        el("span", { class: "spacer" }),
        test,
      ]),
      el("div", { class: "grid grid--metrics" }, [
        metric({ label: "Exits ready", value: ex.ready ?? 0, hint: (ex.total ?? 0) + " in the manifest" }),
        metric({ label: "Spent", value: ex.spent ?? 0, tone: ex.spent ? "warn" : null }),
        metric({ label: "Down", value: ex.down ?? 0, tone: ex.down ? "err" : null }),
        metric({ label: "Free models", value: (d.models || []).length }),
      ]),
      (d.models || []).length ? el("div", { class: "stack--tight" }, d.models.map((m) => el("div", {
        class: "row row--tight mono text-xs", title: m.id }, [
        el("span", { class: "dot dot--" + (m.last_429 ? "err" : m.fail > m.ok ? "warn" : "ok") }),
        el("span", { text: m.id.replace(/^kilo\//, ""), class: "truncate", style: { maxWidth: "46%" } }),
        badge(m.ok + " ok", m.ok ? "ok" : null),
        badge(m.fail + " fail", m.fail ? "warn" : null),
        m.avg_ms != null ? el("span", { class: "faint", text: m.avg_ms + " ms" }) : null,
        m.last_429 ? el("span", { class: "faint", text: "429 " + relative(parseTime(m.last_429)) }) : null,
      ]))) : null,
      (d.models || []).length && !(d.models || []).some((m) => m.ok + m.fail > 0)
        ? el("p", { class: "field__help", text: "Model rows fill in as requests reach each model. Test Kilo probes one request through kilo-auto/free, not every model." })
        : null,
    ]);
    status.textContent = "";
  }

  async function refresh() {
    try { paint(await api.get("/admin/dash/kilo")); }
    catch (e) { status.textContent = "Kilo status unavailable"; }
  }
  refresh();
  return { node, refresh };
}
