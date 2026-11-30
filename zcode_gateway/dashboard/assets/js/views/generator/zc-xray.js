// zc-xray exits. zc-xray-refresh owns them; the gateway reads its manifest, checks
// an exit before a signup, records the exit IP it spent, and can ask for a refresh.
import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { toast, confirmDialog } from "../../core/toast.js";
import { card, table, badge, metric, button, logPane } from "../../core/ui.js";
import { num, relative } from "../../core/format.js";
import { createSubsCard } from "./zc-xray-subs.js";
import { flag as emojiFlag } from "./country-picker.js";

const TONE = { ready: "ok", used: "", down: "err", "not listening": "warn" };
// "DE" -> flag (bundled flag font, so Windows shows it too) + code
const flag = (cc) => !/^[A-Z]{2}$/.test(cc || "") ? "—"
  : el("span", {}, [el("span", { class: "flag", text: emojiFlag(cc) }), " " + cc]);

export async function mount({ root, signal }) {
  const log = logPane({ height: "260px" });
  // created once, so the 10 s page refresh never wipes a URL being typed
  const subs = createSubsCard();
  subs.load();
  const refreshButton = button({ label: "Refresh exits now", icon: "refresh", variant: "primary",
    onClick: requestRefresh });
  const refreshNote = el("span", { class: "muted text-sm" });

  async function requestRefresh() {
    const ok = await confirmDialog({
      title: "Refresh zc-xray exits?",
      body: "zc-xray re-reads your subscriptions, tests the candidates and maps fresh exits onto the "
        + "ports. Exit addresses that served a signup are retired. This usually takes 5–15 minutes; "
        + "signups on zc-xray exits wait for the new list.",
      okLabel: "Refresh now",
    });
    if (!ok) return;
    try {
      await api.post("/admin/dash/local-exits/refresh", {});
      toast("zc-xray refresh requested", "ok");
      setTimeout(load, 3000);
    } catch (e) { toast(e.message, "err"); }
  }

  function paintRefresh(r) {
    refreshButton.hidden = !r;
    if (!r) { refreshNote.textContent = ""; return; }
    refreshButton.disabled = r.running;
    refreshNote.textContent = r.running
      ? "Refreshing… started " + relative((r.started_at || 0) * 1000)
      : r.finished_at
        ? "Last refresh " + relative(r.finished_at * 1000) + (r.result && r.result !== "success" ? " — " + r.result : "")
        : "No refresh has run yet.";
  }

  async function load() {
    let st;
    try { st = await api.get("/admin/dash/local-exits", { signal }); }
    catch (e) { fill(root, card({ title: "zc-xray exits", body: el("p", { text: e.message }) })); return; }
    if (!st.configured) {
      fill(root, el("div", { class: "stack" }, [
        card({ title: "zc-xray exits", desc: "Managed externally by zc-xray-refresh.",
          body: el("p", { class: "muted", text: st.reason }) }),
        subs.node,
      ]));
      return;
    }
    paintRefresh(st.refresh);
    log.write(st.log && st.log.length ? st.log : ["No refresh output yet."]);
    const used = st.exits.filter((e) => e.state === "used").length;
    const down = st.exits.filter((e) => e.state === "down" || e.state === "not listening").length;
    fill(root, el("div", { class: "stack" }, [
      card({
        title: "zc-xray exits",
        desc: "Managed by zc-xray-refresh, which runs only when you ask. Each signup gets one exit, "
          + "checked end to end first; an exit that served a signup is not used again, and the next "
          + "refresh retires its address.",
        body: el("div", { class: "stack" }, [
          el("div", { class: "row" }, [refreshButton, refreshNote]),
          el("div", { class: "grid grid--metrics" }, [
            metric({ label: "Ready", value: num(st.ready) + " of " + num(st.total), tone: st.ready ? "ok" : "warn" }),
            metric({ label: "Used", value: num(used) }),
            metric({ label: "Down", value: num(down), tone: down ? "warn" : null }),
            metric({ label: "Exits from", value: relative(st.refreshed_at * 1000) }),
          ]),
          table({
            columns: [{ label: "Port" }, { label: "Exit IP" }, { label: "Country" }, { label: "Protocol" },
              { label: "Latency", align: "right" }, { label: "State" }],
            rows: st.exits,
            render: (e) => [
              String(e.port), el("span", { class: "mono", text: e.exit_ip }), flag(e.country), e.protocol || "—",
              e.latency_s == null ? "—" : Number(e.latency_s).toFixed(2) + " s",
              el("span", {}, [badge(e.state, TONE[e.state] || ""),
                e.used_at ? el("span", { class: "faint text-xs", text: " " + relative(e.used_at * 1000) }) : null]),
            ],
            empty: { title: "The manifest lists no exits", text: "Press Refresh exits now." },
          }),
        ]),
      }),
      subs.node,
      card({ title: "Last refresh output", body: log.node }),
    ]));
  }
  await load();
  return { refresh: load };
}
