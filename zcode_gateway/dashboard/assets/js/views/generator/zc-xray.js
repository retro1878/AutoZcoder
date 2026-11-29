// zc-xray exits: read-only. zc-xray-refresh owns them; the gateway only reads
// its manifest, checks an exit before a signup and records the exit IP it spent.
import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, table, badge, metric } from "../../core/ui.js";
import { num, relative } from "../../core/format.js";

const TONE = { ready: "ok", used: "", down: "err", "not listening": "warn" };

export async function mount({ root, signal }) {
  async function load() {
    let st;
    try { st = await api.get("/admin/dash/local-exits", { signal }); }
    catch (e) { fill(root, card({ title: "zc-xray exits", body: el("p", { text: e.message }) })); return; }
    if (!st.configured) {
      fill(root, card({ title: "zc-xray exits", desc: "Managed externally by zc-xray-refresh.",
        body: el("p", { class: "muted", text: st.reason }) }));
      return;
    }
    const used = st.exits.filter((e) => e.state === "used").length;
    const down = st.exits.filter((e) => e.state === "down" || e.state === "not listening").length;
    fill(root, el("div", { class: "stack" }, [
      card({
        title: "zc-xray exits",
        desc: "Managed externally by zc-xray-refresh, which maps fresh exits onto these ports each day. "
          + "Each signup gets one exit, checked end to end first; an exit that served a signup is "
          + "not used again, and zc-xray retires its address at the next refresh.",
        body: el("div", { class: "stack" }, [
          el("div", { class: "grid grid--metrics" }, [
            metric({ label: "Ready", value: num(st.ready) + " of " + num(st.total), tone: st.ready ? "ok" : "warn" }),
            metric({ label: "Used", value: num(used) }),
            metric({ label: "Down", value: num(down), tone: down ? "warn" : null }),
            metric({ label: "Refreshed", value: relative(st.refreshed_at * 1000) }),
          ]),
          table({
            columns: [{ label: "Port" }, { label: "Exit IP" }, { label: "Protocol" },
              { label: "Latency", align: "right" }, { label: "State" }],
            rows: st.exits,
            render: (e) => [
              String(e.port), el("span", { class: "mono", text: e.exit_ip }), e.protocol || "—",
              e.latency_s == null ? "—" : Number(e.latency_s).toFixed(2) + " s",
              el("span", {}, [badge(e.state, TONE[e.state] || ""),
                e.used_at ? el("span", { class: "faint text-xs", text: " " + relative(e.used_at * 1000) }) : null]),
            ],
            empty: { title: "The manifest lists no exits", text: "Run zc-xray-refresh." },
          }),
        ]),
      }),
    ]));
  }
  await load();
  return { refresh: load };
}
