// Settings > IP reputation (AbuseIPDB): the key, the report limit, and the scraped
// pool's clean-up after each Scrape + verify. Whether a run checks its exits is
// chosen next to IP sources on Manual signup and Auto Generate.
// The key is write-only: the server answers with its last four characters.
import { el } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, button } from "../../core/ui.js";
import { num } from "../../core/format.js";

export function createReputationCard() {
  const keyInput = el("input", { class: "input input--mono", type: "password", autocomplete: "off",
    placeholder: "AbuseIPDB API key", style: { maxWidth: "340px" } });
  const keyState = el("span", { class: "faint text-xs" });
  const maxInput = el("input", { class: "input", type: "number", min: 0, max: 1000, step: 1,
    style: { width: "90px" } });
  const afterScrape = el("input", { class: "switch__input", type: "checkbox" });
  const msg = el("span", { class: "muted text-xs" });

  function show(s) {
    keyState.textContent = s.key_set ? "Key saved (…" + s.key_hint + ")" : "No key saved";
    maxInput.value = s.max_reports;
    afterScrape.checked = !!s.after_scrape;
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
    title: "IP reputation (AbuseIPDB)",
    desc: "One key and one limit for every IP source. Tick \u201cOnly use exits with \u2264 N reports\u201d "
      + "next to IP sources on Manual signup or Auto Generate, and each exit a signup is about to use "
      + "\u2014 scraped proxy, zc-xray exit, Psiphon or Surfshark \u2014 is checked first and skipped if it "
      + "is over the limit or cannot be scored. zc-xray also filters candidates at each refresh. "
      + "Scores are cached for 7 days; the free plan allows 1,000 lookups a day.",
    body: el("div", { class: "stack" }, [
      el("div", { class: "row" }, [keyInput, keyState]),
      el("div", { class: "row" }, [
        el("label", { class: "field__label", text: "Max reports" }), maxInput,
        el("span", { class: "spacer" }),
        saveButton, clearButton,
      ]),
      el("label", { class: "switch" }, [
        afterScrape, el("span", { class: "switch__track" }),
        el("span", { class: "text-sm", text: "Clean the scraped proxy pool after every Scrape + verify "
          + "(removes proxies over the limit before any run picks them)" }),
      ]),
      msg,
    ]),
  });

  return { node, load };
}
