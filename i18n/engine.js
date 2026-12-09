/* ---------- språk / language ---------- */
const LANGS = { en:"English", no:"Norsk", sv:"Svenska", da:"Dansk", fi:"Suomi", de:"Deutsch", es:"Español", fr:"Français" };
const LANG_LOCALE = { en:"en-GB", no:"nb-NO", sv:"sv-SE", da:"da-DK", fi:"fi-FI", de:"de-DE", es:"es-ES", fr:"fr-FR" };
let LANG = (() => {
  try { const s = localStorage.getItem("omtLang"); if (LANGS[s]) return s; } catch (e) {}
  for (const l of (navigator.languages || [navigator.language || ""])) {
    const b = (l || "").toLowerCase().slice(0, 2);
    if (b === "nb" || b === "nn" || b === "no") return "no";
    if (LANGS[b]) return b;
  }
  return "en";
})();
const I18N_RE = I18N_PAT.map(([re, m]) => [new RegExp(re, "s"), m]);
function trOne(t) {
  const e = I18N[t];
  if (e) {
    if (e[LANG]) return e[LANG];
    return t;                                   // the source language itself
  }
  for (const [re, m] of I18N_RE) {
    const mm = t.match(re);
    if (!mm) continue;
    const tpl = m[LANG];
    if (!tpl) return t;
    return tpl.replace(/\$(\d)/g, (x, i) => tr(mm[+i] ?? ""));
  }
  const g = t.match(/^([^:\n]{1,60}): (.+)$/s);  // "Label: message"
  if (g) {
    const a = trOne(g[1]), b = tr(g[2]);
    if (a !== g[1] || b !== g[2]) return a + ": " + b;
  }
  return t;
}
function tr(t) {
  if (t == null) return t;
  t = String(t);
  if (LANG === "no" && !/[A-Za-z]/.test(t)) return t;
  if (t.includes("\n")) return t.split("\n").map(tr).join("\n");
  const m = t.match(/^(\s*)([\s\S]*?)(\s*)$/);
  const core = m[2];
  if (!core) return t;
  let out = trOne(core);
  if (out === core && core.includes(" · ")) out = core.split(" · ").map(trOne).join(" · ");
  return m[1] + out + m[3];
}
const I18N_SRC = new WeakMap();
function trText(n) {
  const v = n.nodeValue;
  if (!v || !/[A-Za-zÆØÅæøå]/.test(v)) return;
  const rec = I18N_SRC.get(n);
  if (rec && rec.out === v) return;             // our own translation
  const out = tr(v);
  I18N_SRC.set(n, { src: v, out });
  if (out !== v) n.nodeValue = out;
}
function trAttrs(el) {
  if (!el.getAttribute) return;
  for (const a of ["title", "placeholder"]) {
    const v = el.getAttribute(a);
    if (!v) continue;
    el.__i18n = el.__i18n || {};
    const rec = el.__i18n[a];
    if (rec && rec.out === v) continue;
    const out = tr(v);
    el.__i18n[a] = { src: v, out };
    if (out !== v) el.setAttribute(a, out);
  }
}
const I18N_SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA"]);
function trTree(root) {
  if (root.nodeType === 3) { if (!I18N_SKIP.has(root.parentNode?.nodeName)) trText(root); return; }
  if (root.nodeType !== 1 || I18N_SKIP.has(root.nodeName) || root.classList?.contains("notr")) return;
  trAttrs(root);
  const w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
    acceptNode: n => (n.nodeType === 1 && (I18N_SKIP.has(n.nodeName) || n.classList.contains("notr")))
      ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT });
  for (let n = w.nextNode(); n; n = w.nextNode()) n.nodeType === 3 ? trText(n) : trAttrs(n);
}
function retranslate(root) {
  const w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    if (n.nodeType === 3) {
      const rec = I18N_SRC.get(n);
      if (rec && rec.out === n.nodeValue) { const out = tr(rec.src); rec.out = out; n.nodeValue = out; }
    } else if (n.__i18n) {
      for (const [a, rec] of Object.entries(n.__i18n))
        if (n.getAttribute(a) === rec.out) { rec.out = tr(rec.src); n.setAttribute(a, rec.out); }
    }
  }
}
function setLang(l) {
  if (!LANGS[l]) return;
  LANG = l;
  try { localStorage.setItem("omtLang", l); } catch (e) {}
  document.documentElement.lang = l === "no" ? "nb" : l;
  retranslate(document.body);
}
document.documentElement.lang = LANG === "no" ? "nb" : LANG;
(() => {
  const sel = document.getElementById("langsel");
  for (const [k, v] of Object.entries(LANGS)) sel.add(new Option(v, k));
  sel.value = LANG;
  sel.onchange = () => setLang(sel.value);
})();
trTree(document.body);
new MutationObserver(muts => {
  for (const m of muts) {
    if (m.type === "characterData") trText(m.target);
    else if (m.type === "attributes") trAttrs(m.target);
    else m.addedNodes.forEach(trTree);
  }
}).observe(document.body, { subtree: true, childList: true, characterData: true,
                            attributes: true, attributeFilter: ["title", "placeholder"] });
{
  const c = window.confirm.bind(window), a = window.alert.bind(window);
  window.confirm = m => c(tr(m));
  window.alert = m => a(tr(m));
}
