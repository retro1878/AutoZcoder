# OpenCode Free — closeout (2026-12-20)

- **Branch:** `opencode` @ current tip, pushed. **Verdict: do not deploy.** Yield 0/exit (5 fresh exits, all 429 first touch, retry-after 3648–4491s).
- **Final state:** module + shim + wiring + tests exist on `opencode`; acceptance recorded in `docs/opencode-acceptance-20261220.md`. Live gateway untouched.
- **Mergeable:** nothing beyond `G4` (`51e365c`, notify emit return-id fix) — already cherry-picked to `deploy` as `3d7d36e`. Do not touch `deploy`. Do not merge the OpenCode provider.
- **Why closed:** free-tier allowance appears exhausted on Hetzner IP / sampled pool (incl. never-touched exits) even after 6.5 h gap; "wait for retry-after" did not clear (11:18 UTC re-check). Rotation near-useless.
- **Reopen only if:** OpenCode changes free-tier allowance policy (documented or observed). Revisit = one request to ONE fresh exit, record status+retry-after, stop. No pool probe.
- **Read first:** `docs/opencode-free-findings.md` (gate = TLS/HTTP client stack; Bun required; allowance reality/yield). Then `docs/opencode-acceptance-20261220.md`.