// zc-xray subscriptions: Add fetches and checks a subscription and saves it only if
// it lists usable links. URLs carry secret tokens, so the list only ever shows them masked.
import { el, fill } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { toast } from "../../core/toast.js";
import { card, table, badge, button } from "../../core/ui.js";
import { num, relative } from "../../core/format.js";

export function createSubsCard() {
  const urlInput = el("input", { class: "input input--mono", type: "password", autocomplete: "new-password",
    placeholder: "https://… subscription URL", style: { minWidth: "320px", flex: "1" } });
  const msg = el("span", { class: "text-sm" });
  const listBox = el("div");
  let busy = false;

  const setBusy = (on, text) => {
    busy = on;
    addButton.disabled = recheckButton.disabled = on;
    msg.className = "muted text-sm";
    msg.textContent = text || "";
  };

  function paint(rows) {
    fill(listBox, table({
      columns: [{ label: "Subscription" }, { label: "Usable links", align: "right" },
        { label: "Links by type" }, { label: "Checked" }, { label: "" }],
      rows,
      render: (s) => [
        el("span", { class: "mono", text: s.url }),
        el("span", {}, [num(s.usable || 0), s.error ? el("span", {}, [" ", badge("failing", "err")]) : null]),
        el("span", { class: "faint text-xs", title: s.error || "",
          text: Object.entries(s.links || {}).map(([k, v]) => v + " " + k).join(" · ") || "—" }),
        s.checked_at ? relative(s.checked_at * 1000) : "never",
        button({ label: "Remove", variant: "quiet", onClick: () => remove(s) }),
      ],
      empty: { title: "No subscriptions", text: "Add one above; zc-xray-refresh reads this list." },
    }));
  }

  async function load() {
    try { paint((await api.get("/admin/dash/local-exits/subscriptions")).subscriptions); }
    catch (e) { msg.textContent = e.message; }
  }

  async function add() {
    const url = urlInput.value.trim();
    if (!url) { msg.textContent = "Paste a subscription URL first."; return; }
    setBusy(true, "Fetching and checking…");
    try {
      const r = await api.post("/admin/dash/local-exits/subscriptions", { url });
      urlInput.value = "";
      setBusy(false);
      msg.className = "text-sm text-ok";
      msg.textContent = "Added: " + num(r.subscription.usable) + " usable links.";
      load();
    } catch (e) {
      setBusy(false);
      msg.className = "text-sm text-err";
      msg.textContent = e.message;                 // the reason it was not added
    }
  }

  async function remove(s) {
    if (!confirm("Remove " + s.url + " from zc-xray's subscriptions?")) return;
    try { await api.del("/admin/dash/local-exits/subscriptions/" + encodeURIComponent(s.id)); load(); }
    catch (e) { toast(e.message, "err"); }
  }

  async function recheck() {
    setBusy(true, "Fetching every subscription…");
    try { paint((await api.post("/admin/dash/local-exits/subscriptions/recheck", {})).subscriptions); setBusy(false); }
    catch (e) { setBusy(false); msg.textContent = e.message; }
  }

  const addButton = button({ label: "Add", variant: "primary", onClick: () => { if (!busy) add(); } });
  const recheckButton = button({ label: "Re-check all", icon: "refresh", onClick: () => { if (!busy) recheck(); } });
  urlInput.addEventListener("keydown", (e) => { if (e.key === "Enter" && !busy) add(); });

  const node = card({
    title: "Subscriptions",
    desc: "The subscription links zc-xray-refresh turns into exits. Add checks a subscription first and "
      + "saves it only if it lists usable links (vless, vmess, trojan or ss). Changes apply at the next refresh.",
    body: el("div", { class: "stack" }, [
      el("div", { class: "row" }, [urlInput, addButton, recheckButton]),
      msg,
      listBox,
    ]),
  });
  return { node, load };
}
