// OpenCode Free: the third provider — which exits it leaves from, the allowance,
// a test button. Sits on the Proxy page under Kilo's card. Hidden while off
// and nothing is owed; a restart-pending toggle keeps it visible on purpose,
// because the saved state and the running state disagree until then.

import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { toast } from "../../core/toast.js";
import { card, button, badge, metric } from "../../core/ui.js";
import { relative, parseTime } from "../../core/format.js";

const SOURCE_LABEL = { zc_xray: "zc-xray pool", psiphon: "Psiphon", surfshark: "Surfshark" };

export function createOpenCodeCard() {
  const body = el("div", { class: "stack--tight" });
  const status = el("span", { class: "muted text-xs", role: "status" });
  const node = card({
    title: "OpenCode Free",
    desc: "Free models served as OpenCode's own desktop client. The allowance is per network address, so which address a request leaves from is the whole game. Ask for them by name (opencode/…).",
    body: [body],
  });
  node.hidden = true;
  const test = button({ label: "Test OpenCode", icon: "bolt", size: "sm", onClick: async () => {
    test.disabled = true;
    try {
      const r = await api.post("/admin/dash/opencode/test");
      if (r?.error) { toast("OpenCode: " + r.error.message, "err"); return; }
      const st = await api.get("/admin/dash/opencode");
      const last = (st.recent || []).slice(-1)[0] || {};
      toast("OpenCode OK · " + (r.model || "free") + " · exit " + (last.exit || "?") + " · " + (last.ms || "?") + " ms", "ok", 6000);
    } catch (e) { toast(e.message, "err"); }
    finally { test.disabled = false; await refresh(); }
  } });

  function paint(d) {
    // a toggle awaiting its restart stays visible: reading the saved state as
    // the running one is exactly the mistake the badge exists to prevent
    node.hidden = !d?.enabled && !d?.restart_pending;
    if (node.hidden) return;
    const ex = d.exits || {};
    const limited = d.limited_for_s || 0;
    const rotating = !!d.rotate;
    const source = SOURCE_LABEL[d.source] || d.source || "zc-xray pool";
    const cancels = (d.recent || []).filter((r) => r.kind === "client_cancel").length;
    const sourceBadge = rotating
      ? badge("exits: " + source, "ok")
      // intent (the saved rotate_exits) vs effect (rotate, which needs a ready
      // exit): intent on + effect off = configured for exits but none connected
      : d.rotate_exits
        ? badge("exits: none connected yet (" + source + ")", "warn")
        : badge("exits: off · direct, one address", "info");
    fill(body, [
      el("div", { class: "row row--tight" }, [
        sourceBadge,
        d.restart_pending ? badge("restart needed: saved settings are not running yet", "warn") : null,
        d.shape_fault ? badge("request-shape fault: every exit refused at once, exits not spent", "err") : null,
        limited && !d.shape_fault ? badge("allowance spent · retry in " + Math.ceil(limited / 60) + " min", "err") : null,
        !limited && !d.shape_fault ? badge("serving", "ok") : null,
        el("span", { class: "spacer" }),
        test,
      ]),
      el("div", { class: "grid grid--metrics" }, [
        rotating || d.exits?.total > 0
          ? metric({ label: "Exits ready", value: ex.ready ?? 0, hint: (ex.total ?? 0) + " available" })
          : metric({ label: "Address", value: "direct", hint: "this server's own address" }),
        metric({ label: "Spent", value: ex.spent ?? 0, tone: ex.spent ? "warn" : null,
                 hint: d.holds ? d.holds + " held, verdict pending" : null }),
        metric({ label: "Down", value: ex.down ?? 0, tone: ex.down ? "err" : null }),
        metric({ label: "Free models", value: (d.models || []).length, hint: "client " + (d.version || "?") }),
      ]),
      // the ids are codenames (iceman-free); upstream's name and description say what each one is
      (d.models || []).length ? el("div", { class: "stack--tight" }, d.models.map((m) => el("div", {
        class: "row row--tight text-xs",
        title: m.description || "",
      }, [
        el("span", { class: "truncate", text: m.name || m.id, style: { maxWidth: "45%" } }),
        el("span", { class: "mono faint truncate", text: (m.id || "").replace(/^opencode\//, "") }),
        el("span", { class: "faint truncate", text: m.description || "", style: { flex: "1 1 40%" } }),
      ]))) : null,
      (d.recent || []).length ? el("div", { class: "stack--tight" }, d.recent.slice(-20).reverse().map((r) => el("div", {
        class: "row row--tight mono text-xs",
        title: r.model + " · " + (r.exit || "direct"),
      }, [
        el("span", { class: "dot dot--" + (r.kind === "client_cancel" ? "warn" : r.status === 200 ? "ok" : "err") }),
        el("span", { class: "truncate", text: (r.model || "").replace(/^opencode\//, ""), style: { maxWidth: "40%" } }),
        badge(r.kind === "client_cancel" ? "caller left" : String(r.status ?? "?"),
              r.kind === "client_cancel" ? "warn" : r.status === 200 ? "ok" : "err"),
        el("span", { class: "faint", text: relative(parseTime(r.t)) }),
      ]))) : null,
      cancels ? el("p", { class: "field__help",
        text: cancels + " request" + (cancels === 1 ? "" : "s") + " in this list were aborted because the caller left; those cost no allowance." }) : null,
    ]);
    status.textContent = "";
  }

  async function refresh() {
    try { paint(await api.get("/admin/dash/opencode")); }
    catch (e) { status.textContent = "OpenCode status unavailable"; }
  }
  refresh();
  return { node, refresh };
}
