// IP Routes > Edge relays: the gateway's own chat traffic to z.ai, not signups
// (signups use the IP sources on Manual signup / Auto Generate).
import { el, fill } from "../../core/dom.js";
import { createRelaysCard } from "./relays.js";

export async function mount({ root }) {
  const relays = createRelaysCard();
  fill(root, el("div", { class: "stack" }, [
    el("p", { class: "muted text-sm", text: "Relays carry API requests from your clients to z.ai "
      + "through other egress addresses. They do not affect signups." }),
    relays.node,
  ]));
  await relays.refresh();
  return { refresh: () => relays.refresh() };
}
