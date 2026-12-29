# Measured checks

Steps 2 (baseline) and 7 (post-build) of `/ui-elevate` run deterministic computed-style checks against the running page before any model critique.

Run `scripts/measure.js` through `agent-browser eval` under the saved session with `window.__uiElevateRoot` set to the area's root selector (defaults to `main`). It automates **M1–M6** and returns a `summary` count object plus per-check failure arrays. Keyboard focus-visible contrast is verified by hand while tabbing (`agent-browser press Tab`).

## The checks

- **M1 — spacing scale:** Non-zero margin, padding, and gap values should sit on the 4px scale (`2px`/`6px` allowed only inside an icon-and-visible-label pair).
- **M2 — type scale:** Collects distinct computed font sizes (`M2sizes`). If `window.__uiElevateTypeScale` is set (an array of allowed px sizes), checks every text node against it; otherwise flags when more than 4 distinct font sizes are active in the area.
- **M3 — text contrast:** Composites alpha through ancestors against the nearest opaque background (`4.5:1` normal text, `3:1` large text).
- **M4 — token colours:** Resolves every `--color-*` custom property from `:root` (when the repo defines them) and flags visible colors outside the token set. Reports `tokensFound: 0` cleanly on repos without `--color-*` tokens.
- **M5 — target size:** Checks interactive bounding boxes against `matchMedia('(pointer: fine)')`: navigation rows (`role=tree`, `nav`, `aside`) require `>= 28px` height (`36px` coarse); other controls require `>= 36px` in both dimensions; hard floor `24px`.
- **M6 — line length:** On prose `<p>` paragraphs (`>= 80` visible characters), estimates characters per line and flags lines outside `45–85` characters.
- **Focus visible (manual via `Tab`):** Confirm every keyboard-focused interactive element draws a clear, high-contrast focus indicator.
