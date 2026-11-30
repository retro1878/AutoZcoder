// Countries a run may exit from, for every IP source it uses. Empty = any country.
// The options are the countries the ticked sources can reach right now, with counts.
import { el, fill } from "../../core/dom.js";

const NAMES = typeof Intl !== "undefined" && Intl.DisplayNames
  ? new Intl.DisplayNames(["en"], { type: "region" }) : null;
const name = (cc) => { try { return NAMES?.of(cc) || cc; } catch (_) { return cc; } };
export const flag = (cc) => /^[A-Z]{2}$/.test(cc || "")
  ? String.fromCodePoint(...[...cc].map((c) => 0x1f1e6 + c.charCodeAt(0) - 65)) : "";

export function createCountryPicker({ onChange, disabled = () => false } = {}) {
  let selected = [];
  let counts = {};
  const summary = el("summary", { class: "select country-picker__summary" });
  const list = el("div", { class: "country-picker__list" });
  const node = el("details", { class: "country-picker" }, [summary, list]);

  function paintSummary() {
    fill(summary, selected.length
      ? ["Countries: ", ...selected.flatMap((cc, i) => [i ? ", " : "", el("span", { class: "flag", text: flag(cc) }), " " + cc])]
      : "Countries: any");
    summary.title = "Exits must be in one of these countries (all IP sources). "
      + "My network and Pinned proxy are not filtered.";
  }

  function paintList() {
    const codes = [...new Set([...Object.keys(counts), ...selected])].sort((a, b) => name(a).localeCompare(name(b)));
    const any = el("label", { class: "checkline" }, [
      el("input", { type: "checkbox", checked: !selected.length, disabled: disabled(),
        on: { change: () => { selected = []; changed(); } } }),
      el("span", { text: "Any country" }),
    ]);
    fill(list, [any, ...codes.map((cc) => el("label", { class: "checkline" }, [
      el("input", { type: "checkbox", checked: selected.includes(cc), disabled: disabled(),
        on: { change: (e) => {
          selected = e.target.checked ? [...selected, cc] : selected.filter((c) => c !== cc);
          changed();
        } } }),
      el("span", {}, [el("span", { class: "flag", text: flag(cc) }),
        " " + name(cc) + " (" + (counts[cc] || 0) + ")"]),
    ]))]);
    if (!codes.length) list.append(el("div", { class: "faint text-xs", text: "No exit countries known yet." }));
  }

  function changed() { paintSummary(); paintList(); onChange?.(selected.slice()); }

  return {
    node,
    get: () => selected.slice(),
    set(values) { selected = Array.isArray(values) ? values.slice() : []; paintSummary(); paintList(); },
    /** countsBySource: {pool: {DE: 3}, local: {...}, psiphon: {...}}; sources: the ticked ones */
    setOptions(countsBySource, sources) {
      counts = {};
      for (const source of sources || []) {
        for (const [cc, n] of Object.entries((countsBySource || {})[source] || {})) counts[cc] = (counts[cc] || 0) + n;
      }
      paintList();
    },
  };
}
