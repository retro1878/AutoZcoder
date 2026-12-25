// Claim history: what every finished claim did, newest first. The Workers
// board forgets on restart; this is the record that stays.

import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { toast, confirmDialog } from "../../core/toast.js";
import { card, badge, button } from "../../core/ui.js";
import { relative, parseTime } from "../../core/format.js";

export function createClaimHistoryCard() {
  const body = el("div", { class: "stack--tight" });
  const state = el("span", { class: "muted text-xs", role: "status" });
  let count = 0;
  const node = card({
    title: "Claim history",
    desc: "Every finished claim, newest first: the account, the route, and what z.ai answered. Kept across restarts.",
    actions: [
      state,
      button({ label: "Clear", icon: "trash", variant: "danger", title: "Forget the whole claim history",
        onClick: () => clear() }),
    ],
    body, flush: true,
  });

  function paint(rows) {
    count = rows.length;
    if (!rows.length) {
      fill(body, el("p", { class: "empty__text", text: "No claims have finished yet." }));
      return;
    }
    fill(body, rows.slice(0, 60).map((r) => el("div", {
      class: "row row--tight mono text-xs", title: r.error || "",
      style: { padding: "4px 0", borderBottom: "1px solid var(--border)" },
    }, [
      el("span", { class: "faint", text: relative(parseTime(r.ts)), style: { minWidth: "84px" } }),
      el("span", { class: "truncate", text: r.email || "", style: { maxWidth: "38%" } }),
      badge(r.dry_run ? "check" : r.landed ? "granted" : r.state, r.landed ? "ok" : r.dry_run ? "info" : r.state === "failed" ? "err" : "warn"),
      el("span", { class: "faint", text: r.mode || "" }),
      el("span", { class: "faint truncate", text: (r.granted && r.granted.length ? r.granted.join(", ")
        : r.error || (r.candidates && r.candidates.length ? "would claim " + r.candidates.join(", ") : "")), style: { flex: 1 } }),
    ])));
  }

  async function refresh() {
    try {
      const r = await api.get("/admin/dash/claims/history");
      paint(r.rows || []);
      state.textContent = count ? `${count} recorded` : "";
    } catch (e) { state.textContent = "History unavailable"; }
  }

  async function clear() {
    if (!count) { toast("Claim history is already empty", "warn"); return; }
    const ok = await confirmDialog({
      title: "Clear the claim history?",
      body: "Forgets every recorded claim on this page. Accounts and plans are not touched; "
        + "new claims will be recorded from now on.",
      okLabel: "Clear",
      danger: true,
    });
    if (!ok) return;
    try {
      const r = await api.del("/admin/dash/claims/history");
      toast(`${r.cleared || 0} claim record(s) cleared`, "ok");
    } catch (e) { toast("Could not clear the claim history: " + e.message, "err"); }
    refresh();
  }
  refresh();
  return { node, refresh };
}
