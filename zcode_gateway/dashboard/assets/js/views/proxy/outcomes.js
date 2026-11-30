// Settings > What worked: signups and plans grouped by what we know about the exit
// (source, AbuseIPDB usage type / reports / confidence, country). Read from the
// outcome log and the caches only; it never looks anything up.
import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, table, button } from "../../core/ui.js";
import { num } from "../../core/format.js";

const GROUPS = [["source", "IP source"], ["usage", "Usage type"], ["reports", "Reports (90 days)"],
  ["confidence", "Confidence"], ["country", "Country"]];
const SOURCE = { pool: "Proxy pool", local: "zc-xray", psiphon: "Psiphon", surfshark: "Surfshark",
  direct: "My network", pin: "Pinned proxy", vpn: "VPN" };

export function createOutcomesCard() {
  const body = el("div", { class: "stack" });
  const pick = el("select", { class: "select", style: { maxWidth: "200px" }, on: { change: () => paint() } },
    GROUPS.map(([v, t]) => el("option", { value: v, text: "By " + t.toLowerCase() })));
  let data = null;

  function paint() {
    if (!data) return;
    const rows = (data.groups[pick.value] || []).slice(0, 15);
    fill(body, [
      el("div", { class: "row" }, [
        pick,
        el("span", { class: "muted text-sm", text: num(data.total) + " signups recorded, "
          + num(data.with_plan) + " got a plan" }),
      ]),
      table({
        columns: [{ label: GROUPS.find(([v]) => v === pick.value)[1] }, { label: "Signups", align: "right" },
          { label: "Got a plan", align: "right" }, { label: "Rate", align: "right" }],
        rows,
        render: (r) => [pick.value === "source" ? (SOURCE[r.key] || r.key) : r.key, num(r.signups), num(r.plans),
          r.signups ? Math.round((100 * r.plans) / r.signups) + "%" : "—"],
        empty: { title: "Nothing recorded yet", text: "Each account a signup creates is counted here." },
      }),
    ]);
  }

  async function load() {
    try { data = await api.get("/admin/dash/exit-outcomes"); paint(); }
    catch (e) { fill(body, el("p", { class: "muted", text: e.message })); }
  }

  const node = card({
    title: "What worked",
    desc: "Accounts created and whether they got a plan, grouped by the exit they signed up from. "
      + "Use it to decide whether a reputation rule is worth its lookups: facts come from addresses a "
      + "run already checked, so exits used without the check show as “not scored”.",
    actions: [button({ label: "Reload", icon: "refresh", onClick: load })],
    body,
  });
  return { node, load };
}
