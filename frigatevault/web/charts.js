'use strict';

/* Gráficos en SVG, sin librerías.
 *
 * Todo lo que se dibuja aquí sale de datos que ya tenemos; no hay CDN ni
 * dependencias que mantener. Las barras se dibujan con un viewBox fijo y
 * `preserveAspectRatio="none"`, así el gráfico se estira con la tarjeta sin
 * recalcular nada al redimensionar. */

const NS = 'http://www.w3.org/2000/svg';

// Paleta estable por cámara: el mismo nombre siempre da el mismo color, para
// que el color signifique lo mismo en la barra apilada, en la tabla y en los
// gráficos.
const PALETA = ['#0ea5e9', '#22c55e', '#f59e0b', '#ef4444', '#a855f7',
                '#6366f1', '#14b8a6', '#ec4899'];

const colorCache = new Map();
function colorDe(nombre) {
  if (colorCache.has(nombre)) return colorCache.get(nombre);
  let h = 0;
  for (let i = 0; i < nombre.length; i++) h = (h * 31 + nombre.charCodeAt(i)) >>> 0;
  // Dos cámaras del mismo color no se distinguen: si ya lo tiene otra, el
  // siguiente libre, mientras queden.
  const usados = new Set(colorCache.values());
  while (colorCache.size < PALETA.length && usados.has(PALETA[h % PALETA.length])) h++;
  const c = PALETA[h % PALETA.length];
  colorCache.set(nombre, c);
  return c;
}

function svg(tag, attrs) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  return e;
}

/* Barras verticales con eje temporal. `puntos` = [{t, v}]. */
function barras(puntos, opts = {}) {
  const {
    alto = 90, color = 'var(--accent)', formato = (v) => v,
    etiquetas = 5, resaltarCero = true,
  } = opts;

  const cont = document.createElement('div');
  cont.className = 'chart';
  if (!puntos.length) {
    cont.appendChild(Object.assign(document.createElement('p'),
      { className: 'note', textContent: T('sin datos todavía') }));
    return cont;
  }

  const max = Math.max(...puntos.map((p) => p.v), 1);
  const n = puntos.length;
  const W = 1000, H = 100, gap = n > 120 ? 0.15 : 0.3;
  const ancho = W / n;

  const s = svg('svg', {
    viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'none',
    class: 'chart-svg', style: `height:${alto}px`,
  });

  puntos.forEach((p, i) => {
    const h = p.v > 0 ? Math.max(2, (p.v / max) * (H - 4)) : (resaltarCero ? 1 : 0);
    if (!h) return;
    const r = svg('rect', {
      x: (i * ancho + ancho * gap / 2).toFixed(2),
      y: (H - h).toFixed(2),
      width: Math.max(0.5, ancho * (1 - gap)).toFixed(2),
      height: h.toFixed(2),
      // Las horas sin nada se dibujan como una raya en vez de dejar un hueco:
      // un valle se lee, una ausencia se confunde con el fondo. Con opacidad,
      // porque en tema oscuro el color de línea casi no se ve.
      fill: p.v > 0 ? color : 'var(--dim)',
      opacity: p.v > 0 ? 1 : 0.35,
    });
    const t = new Date(p.t * 1000);
    r.appendChild(Object.assign(document.createElementNS(NS, 'title'),
      { textContent: `${t.toLocaleString()} — ${formato(p.v)}` }));
    s.appendChild(r);
  });
  cont.appendChild(s);

  const eje = document.createElement('div');
  eje.className = 'chart-axis';
  const paso = Math.max(1, Math.floor(n / etiquetas));
  for (let i = 0; i < n; i += paso) {
    const d = new Date(puntos[i].t * 1000);
    const sp = document.createElement('span');
    sp.textContent = d.getHours().toString().padStart(2, '0') + ':00';
    sp.style.left = `${(100 * (i + 0.5) / n).toFixed(2)}%`;      // debajo de su barra
    eje.appendChild(sp);
  }
  cont.appendChild(eje);
  return cont;
}

/* Barra apilada: `partes` = [{label, value, color}]. */
function apilada(partes, opts = {}) {
  const { alto = 14, formato = (v) => v } = opts;
  const total = partes.reduce((a, p) => a + p.value, 0) || 1;
  const cont = document.createElement('div');
  cont.className = 'stack';
  cont.style.height = `${alto}px`;
  partes.forEach((p) => {
    const i = document.createElement('i');
    i.style.width = `${(100 * p.value / total).toFixed(3)}%`;
    i.style.background = p.color || colorDe(p.label);
    i.title = `${p.label}: ${formato(p.value)} (${(100 * p.value / total).toFixed(1)} %)`;
    cont.appendChild(i);
  });
  return cont;
}

/* Barra de ocupación con su rótulo, al estilo de "461 GiB / 916 GiB · 50 %". */
function ocupacion(usado, total, opts = {}) {
  const { formato = (v) => v, aviso = 0.7, critico = 0.9 } = opts;
  const pct = total ? usado / total : 0;
  const cont = document.createElement('div');
  const cab = document.createElement('div');
  cab.className = 'row-between';
  cab.innerHTML = `<span>${formato(usado)} <span class="dim">/ ${formato(total)}</span></span>`
    + `<span class="dim">${(pct * 100).toFixed(pct < 0.01 ? 2 : 1)} %</span>`;
  cont.appendChild(cab);
  const bar = document.createElement('div');
  bar.className = 'bar';
  const i = document.createElement('i');
  i.style.width = `${Math.min(100, pct * 100)}%`;
  if (pct >= critico) i.className = 'bad';
  else if (pct >= aviso) i.className = 'warn';
  bar.appendChild(i);
  cont.appendChild(bar);
  return cont;
}

window.FVCharts = { barras, apilada, ocupacion, colorDe, PALETA };
