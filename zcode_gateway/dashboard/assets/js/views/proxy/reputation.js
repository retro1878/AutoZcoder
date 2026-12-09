// Settings > IP reputation (AbuseIPDB): the key and the rules a run applies when it
// ticks "Only use exits with ..." next to IP sources on Manual signup or Auto Generate.
// The key is write-only: the server answers with its last four characters.
import { el } from "../../core/dom.js";
import { api } from "../../core/api.js";
import { card, button } from "../../core/ui.js";

export function createReputationCard() {
  const keyInput = el("input", { class: "input input--mono", type: "password", autocomplete: "new-password",
    placeholder: "AbuseIPDB API key", style: { maxWidth: "340px" } });
  const keyState = el("span", { class: "faint text-xs" });
  const mode = el("select", { class: "select", style: { maxWidth: "220px" } }, [
    el("option", { value: "reports", text: "Reports in the last 90 days" }),
    el("option", { value: "confidence", text: "AbuseIPDB confidence (0–100)" }),
  ]);
  const maxReports = el("input", { class: "input", type: "number", min: 0, max: 1000, step: 1, style: { width: "90px" } });
  const maxConfidence = el("input", { class: "input", type: "number", min: 0, max: 100, step: 1, style: { width: "90px" } });
  const reportsField = el("span", { class: "row row--tight" }, [el("span", { class: "text-sm", text: "at most" }), maxReports]);
  const confidenceField = el("span", { class: "row row--tight" }, [el("span", { class: "text-sm", text: "at most" }), maxConfidence]);
  const skipDc = el("input", { type: "checkbox" });
  const afterScrape = el("input", { class: "switch__input", type: "checkbox" });
  const msg = el("span", { class: "muted text-xs" });

  const paintMode = () => {
    reportsField.hidden = mode.value !== "reports";
    confidenceField.hidden = mode.value !== "confidence";
  };
  mode.addEventListener("change", paintMode);

  function show(s) {
    keyState.textContent = s.key_set ? "Key saved (…" + s.key_hint + ")" : "No key saved";
    mode.value = s.limit_mode || "reports";
    maxReports.value = s.max_reports;
    maxConfidence.value = s.max_confidence ?? 25;
    skipDc.checked = !!s.skip_datacenter;
    afterScrape.checked = !!s.after_scrape;
    paintMode();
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

  const whole = (input, hi) => {
    const v = Number(input.value);
    return input.value.trim() !== "" && Number.isInteger(v) && v >= 0 && v <= hi ? v : null;
  };
  const saveButton = button({ label: "Save", variant: "primary", onClick: () => {
    const reports = whole(maxReports, 1000);
    const confidence = whole(maxConfidence, 100);
    if (reports === null) { msg.textContent = "Max reports must be a whole number from 0 to 1000."; return; }
    if (confidence === null) { msg.textContent = "Max confidence must be a whole number from 0 to 100."; return; }
    save({ abuseipdb_key: keyInput.value.trim(), limit_mode: mode.value, max_reports: reports,
      max_confidence: confidence, skip_datacenter: skipDc.checked, after_scrape: afterScrape.checked });
  } });
  const clearButton = button({ label: "Remove key", variant: "quiet", onClick: () => {
    if (confirm("Remove the saved AbuseIPDB key?")) save({ clear_key: true });
  } });

  const node = card({
    title: "IP reputation (AbuseIPDB)",
    desc: "Tick “Only use exits with …” next to IP sources on Manual signup or Auto Generate, "
      + "and each exit a signup is about to use — scraped proxy, zc-xray exit, Psiphon or Surfshark — is "
      + "checked here first and skipped if it fails these rules or cannot be scored. Nothing is looked up "
      + "otherwise. Scores are cached for 7 days; the free plan allows 1,000 lookups a day.",
    body: el("div", { class: "stack" }, [
      el("div", { class: "row" }, [keyInput, keyState]),
      el("div", { class: "row" }, [
        el("label", { class: "field__label", text: "Limit by" }), mode, reportsField, confidenceField,
      ]),
      el("label", { class: "checkline",
        title: "AbuseIPDB's usage type Data Center/Web Hosting/Transit. Off by default: most clean exits are data-centre addresses." },
        [skipDc, el("span", { text: "Skip data-centre addresses (hosting / transit)" })]),
      el("label", { class: "switch" }, [
        afterScrape, el("span", { class: "switch__track" }),
        el("span", { class: "text-sm", text: "Clean the scraped proxy pool after every Scrape + verify "
          + "(scores the whole pool: hundreds of lookups)" }),
      ]),
      el("div", { class: "row" }, [saveButton, clearButton, msg]),
    ]),
  });

  return { node, load };
}
