// Repo-agnostic deterministic design checks for /ui-elevate (M1–M6).
//
// Run via agent-browser eval after optionally setting window.__uiElevateRoot (default: "main")
// and window.__uiElevateTypeScale (optional array of allowed px sizes; defaults to <= 4 distinct sizes):
//   agent-browser --session <name> eval "window.__uiElevateRoot='main'; $(cat ~/.claude/skills/ui-elevate/scripts/measure.js)"
(() => {
  const root = document.querySelector(window.__uiElevateRoot || "main");
  if (!root) return JSON.stringify({ error: `root not found: ${window.__uiElevateRoot || "main"}` });
  const vis = (e) => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none" && !e.closest("[hidden], .sr-only");
  };
  const els = [...root.querySelectorAll("*")].filter(vis);
  const name = (e) => (e.getAttribute("aria-label") || e.getAttribute("data-testid") || e.textContent || e.tagName).trim().replace(/\s+/g, " ").slice(0, 40);
  const out = { summary: {}, tokensFound: 0, M1: [], M2: [], M2sizes: {}, M3: [], M4: [], M5: [], M6: [], pointerFine: matchMedia("(pointer: fine)").matches };

  function parse(c) {
    const m = c.match(/rgba?\(([^)]+)\)/);
    if (!m) return null;
    const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number);
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
  }
  function rgbKey(c) {
    const p = parse(c);
    return p ? `${Math.round(p.r)},${Math.round(p.g)},${Math.round(p.b)}` : c;
  }

  const tokens = new Set(["255,255,255", "0,0,0"]);
  let discoveredTokens = 0;
  const probe = document.createElement("div");
  document.body.appendChild(probe);
  for (const sheet of document.styleSheets) {
    let rules;
    try { rules = sheet.cssRules; } catch { continue; }
    const walk = (rule) => {
      if (rule.style) {
        for (const prop of rule.style) {
          if (!prop.startsWith("--color-")) continue;
          discoveredTokens += 1;
          probe.style.color = rule.style.getPropertyValue(prop).trim();
          tokens.add(rgbKey(getComputedStyle(probe).color));
        }
      }
      if (rule.cssRules) for (const child of rule.cssRules) walk(child);
    };
    for (const rule of rules) walk(rule);
  }
  probe.remove();
  out.tokensFound = discoveredTokens;

  const lum = ({ r, g, b }) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const bgOf = (e) => {
    const layers = [];
    for (let n = e; n; n = n.parentElement) {
      const p = parse(getComputedStyle(n).backgroundColor);
      if (p && p.a > 0) { layers.push(p); if (p.a >= 1) break; }
    }
    let c = { r: 255, g: 255, b: 255 };
    for (const l of layers.reverse()) c = { r: l.r * l.a + c.r * (1 - l.a), g: l.g * l.a + c.g * (1 - l.a), b: l.b * l.a + c.b * (1 - l.a) };
    return c;
  };
  const typeScale = Array.isArray(window.__uiElevateTypeScale) ? window.__uiElevateTypeScale : null;

  for (const e of els) {
    const s = getComputedStyle(e);
    for (const p of ["marginTop", "marginBottom", "marginLeft", "marginRight", "paddingTop", "paddingBottom", "paddingLeft", "paddingRight", "columnGap", "rowGap"]) {
      const v = parseFloat(s[p]);
      if (!v || Number.isNaN(v)) continue;
      const a = Math.abs(v);
      if (a === 1 && e.matches(".sr-only")) continue;
      const visibleLabel = (c) => c.nodeType === 3
        ? c.textContent.trim()
        : c.nodeType === 1 && c.tagName !== "svg" && !c.matches(".sr-only, [aria-hidden=true], [hidden]") && vis(c) && c.textContent.trim();
      const iconPair = (n) => !!n && !!n.querySelector(":scope > svg") && [...n.childNodes].some(visibleLabel);
      const pairOk = (a === 2 || a === 6) && (iconPair(e) || iconPair(e.parentElement));
      if (a % 4 !== 0 && !pairOk) out.M1.push(`${name(e)} ${p}=${v}`);
    }
    const hasText = [...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
    if (hasText) {
      const fs = parseFloat(s.fontSize);
      out.M2sizes[fs] = (out.M2sizes[fs] || 0) + 1;
      if (typeScale && !typeScale.includes(fs)) out.M2.push(`${name(e)} ${fs}px`);
      const fg = parse(s.color);
      if (fg) {
        const bg = bgOf(e);
        const fgc = { r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a), b: fg.b * fg.a + bg.b * (1 - fg.a) };
        const L1 = lum(fgc);
        const L2 = lum(bg);
        const ratio = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
        const large = fs >= 24 || (fs >= 18.66 && +s.fontWeight >= 700);
        if (ratio < (large ? 3 : 4.5)) out.M3.push(`${name(e)} ${ratio.toFixed(2)} (${s.color} on ${Math.round(bg.r)},${Math.round(bg.g)},${Math.round(bg.b)})`);
      }
    }
    if (discoveredTokens > 0) {
      for (const p of ["color", "backgroundColor", "borderTopColor", "borderRightColor", "borderBottomColor", "borderLeftColor", "outlineColor", "fill"]) {
        const c = s[p];
        const q = parse(c);
        if (!q || q.a === 0) continue;
        if (p === "fill" && !(e instanceof SVGElement)) continue;
        if (p.startsWith("border") && parseFloat(s[p.replace("Color", "Width")]) === 0) continue;
        if (p === "outlineColor" && s.outlineStyle === "none") continue;
        if (!tokens.has(rgbKey(c))) out.M4.push(`${name(e)} ${p}=${c}`);
      }
    }
    if (e.matches('button, a[href], [role=treeitem][tabindex], input, select, [tabindex="0"]')) {
      const r = e.getBoundingClientRect();
      const nav = !!e.closest("[role=tree], nav, aside");
      const min = nav && out.pointerFine ? 28 : 36;
      if (r.height < 24 || r.width < 24) out.M5.push(`FLOOR ${name(e)} ${Math.round(r.width)}x${Math.round(r.height)}`);
      else if (r.height < min || (!nav && r.width < min)) out.M5.push(`${name(e)} ${Math.round(r.width)}x${Math.round(r.height)} min=${min}${nav ? " nav" : ""}`);
    }
    if (e.tagName === "P" && !e.closest("nav, aside, [role=tree]")) {
      const textLen = (e.textContent || "").trim().replace(/\s+/g, " ").length;
      if (textLen >= 80) {
        const fs = parseFloat(s.fontSize) || 14;
        const innerW = e.getBoundingClientRect().width - (parseFloat(s.paddingLeft) || 0) - (parseFloat(s.paddingRight) || 0);
        const estChars = Math.round(innerW / (fs * 0.52));
        if (estChars < 45 || estChars > 85) out.M6.push(`${name(e)} ~${estChars}ch (width=${Math.round(innerW)}px, ${fs}px)`);
      }
    }
  }
  if (!typeScale && Object.keys(out.M2sizes).length > 4) {
    out.M2.push(`distinct_sizes=${Object.keys(out.M2sizes).length} (recommended max 4: ${Object.keys(out.M2sizes).join(",")})`);
  }
  out.M4 = [...new Set(out.M4)].slice(0, 30);
  out.M1 = [...new Set(out.M1)].slice(0, 40);
  out.M6 = [...new Set(out.M6)].slice(0, 20);
  out.summary = {
    M1: out.M1.length,
    M2: out.M2.length,
    M3: out.M3.length,
    M4: out.M4.length,
    M5: out.M5.length,
    M6: out.M6.length,
  };
  return JSON.stringify(out, null, 1);
})();
