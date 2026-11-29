// AbuseIPDB reputation check: the key, the report limit, and the run button.
// The key is write-only: the server answers with its last four characters.
import { el } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, button } from "../../core/ui.js";
import { num } from "../../core/format.js";

export function createReputationCard(runCheck) {
  const keyInput = el("input", { class: "input input--mono", type: "password", autocomplete: "off",
    placeholder: "AbuseIPDB API key", style: { maxWidth: "340px" } });
  const keyState = el("span", { class: "faint text-xs" });
  const maxInput = el("input", { class: "input", type: "number", min: 0, max: 1000, step: 1,
    style: { width: "90px" } });
  const afterScrape = el("input", { class: "switch__input", type: "checkbox" });
  const msg = el("span", { class: "muted text-xs" });
  const result = el("span", { class: "text-sm" });
  const runButton = button({ label: "Reputation check", icon: "check", onClick: () => runCheck() });

  function show(s) {
    keyState.textContent = s.key_set ? "Key saved (…" + s.key_hint + ")" : "No key saved";
    maxInput.value = s.max_reports;
    afterScrape.checked = !!s.after_scrape;
    runButton.title = s.key_set ? "Score every usable proxy and remove those over the limit"
      : "Save an AbuseIPDB key first";
  }

  async function load() {
    try { show(await api.get("/admin/dash/reputation")); }
    catch (e) { msg.textContent = e.message; }
  }

  async function save(body) {
    msg.textContent = "Saving…";
    try {
      show(await api.put("/admin/dash/reputation", body));
      keyInput.value = "";
      msg.textContent = "Saved.";
    } catch (e) { msg.textContent = e.message; }
  }

  const saveButton = button({ label: "Save", variant: "primary", onClick: () => {
    const max = Number(maxInput.value);
    if (maxInput.value.trim() === "" || !Number.isInteger(max) || max < 0 || max > 1000) {
      msg.textContent = "Max reports must be a whole number from 0 to 1000.";
      return;
    }
    save({ abuseipdb_key: keyInput.value.trim(), max_reports: max, after_scrape: afterScrape.checked });
  } });
  const clearButton = button({ label: "Remove key", variant: "quiet", onClick: () => {
    if (confirm("Remove the saved AbuseIPDB key?")) save({ clear_key: true });
  } });

  const node = card({
    title: "Reputation (AbuseIPDB)",
    desc: "Scores each usable proxy's exit address and removes those reported more than the limit. "
      + "Proxies that could not be scored (quota, errors) stay and are scored next time. "
      + "Scores are cached for 7 days; the free plan allows 1,000 lookups a day. "
      + "Local exits (127.0.0.1) are left alone.",
    body: el("div", { class: "stack" }, [
      el("div", { class: "row" }, [keyInput, keyState]),
      el("div", { class: "row" }, [
        el("label", { class: "field__label", text: "Max reports" }), maxInput,
        el("label", { class: "switch" }, [
          afterScrape, el("span", { class: "switch__track" }),
          el("span", { class: "text-sm", text: "Check after every Scrape + verify" }),
        ]),
        el("span", { class: "spacer" }),
        saveButton, clearButton,
      ]),
      el("div", { class: "row" }, [runButton, result, msg]),
    ]),
  });

  return {
    node,
    runButton,
    load,
    paint(stats) {
      const r = stats && stats.reputation;
      const p = stats && stats.reputation_progress;
      result.textContent = p && !r ? "Checking " + num(p.done) + " / " + num(p.total)
          + " (" + num(p.removed) + " to remove)…"
        : !r ? ""
        : r.error === "no_key" ? "Last check: no key saved."
        : r.error === "auth" ? "Last check: AbuseIPDB refused the key; nothing was removed."
        : "Last check: removed " + num(r.removed) + ", " + num(r.unscored) + " not scored yet (kept), "
          + num(r.kept) + " usable left, " + num(r.lookups) + " lookups.";
    },
  };
}
