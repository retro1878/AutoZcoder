// Claim history: what every finished claim did, newest first. The Workers
// board forgets on restart; this is the record that stays.

import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, badge } from "../../core/ui.js";
import { relative, parseTime } from "../../core/format.js";

export function createClaimHistoryCard() {
  const body = el("div", { class: "stack--tight" });
  const node = card({
    title: "Claim history",
    desc: "Every finished claim, newest first: the account, the route, and what z.ai answered. Kept across restarts.",
    body, flush: true,
  });
  const state = el("span", { class: "muted text-xs", role: "status" });

  function paint(rows) {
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
      state.textContent = "";
    } catch (e) { state.textContent = "History unavailable"; }
  }
  refresh();
  return { node, refresh };
}
