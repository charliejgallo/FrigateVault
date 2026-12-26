'use strict';

/* Traducción del panel. `/i18n.js` deja en `FV_I18N` el idioma y sus textos; la
 * clave es la frase en español (ver frigatevault/i18n.py). */

function T(texto, ...args) {
  const t = FV_I18N.texts[texto] ?? texto;
  return args.length ? t.replace(/\{(\d+)\}/g, (m, i) => args[i] ?? '') : t;
}

/* Los textos fijos del HTML. Lo que lleva etiquetas dentro se marca con `data-t`
 * y se traduce entero, para no partir la frase; el resto, nodo a nodo. */
(function () {
  document.documentElement.lang = FV_I18N.lang;
  if (FV_I18N.lang === 'es') return;
  const limpio = (s) => s.replace(/\s+/g, ' ').trim();
  document.querySelectorAll('[data-t]').forEach((e) => {
    e.innerHTML = T(limpio(e.innerHTML));
  });
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) {
    const n = w.currentNode, k = limpio(n.data);
    if (k && !n.parentElement.closest('script, style, [data-t]')) {
      n.data = n.data.replace(/\S[\s\S]*\S|\S/, () => T(k));
    }
  }
  document.querySelectorAll('[placeholder]').forEach((e) => {
    e.placeholder = T(e.placeholder);
  });
})();
