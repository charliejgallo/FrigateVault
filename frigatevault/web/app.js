'use strict';

const GIB = 1024 ** 3;
const $ = (s) => document.querySelector(s);
const el = (t, cls, txt) => { const e = document.createElement(t);
  if (cls) e.className = cls; if (txt !== undefined) e.textContent = txt; return e; };

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (r.status === 401) {
    // La sesión caducó o el servicio se reinició —las sesiones viven en
    // memoria—. Sin esto, el panel se queda mostrando listas vacías y el vídeo
    // falla con un "Format error" que no dice nada del problema real.
    location.reload();
    throw new Error('sesión caducada');
  }
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}
const post = (p, body) => api(p, { method: 'POST',
  headers: { 'content-type': 'application/json' }, body: JSON.stringify(body || {}) });
const put = (p, body) => api(p, { method: 'PUT',
  headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });

// Base 1024 con las etiquetas que le corresponden: mezclar "GB" decimal con
// divisiones por 1024 son 300 GB de diferencia en un tope de 3 TB.
function bytes(n) {
  if (n === null || n === undefined) return '—';
  const u = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let i = 0; n = Number(n);
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
}
function dias(d, inalcanzable) {
  // El backend manda null cuando el límite no se alcanza nunca (inf no es JSON
  // válido), con una marca aparte para no confundirlo con "no se sabe".
  if (inalcanzable) return 'nunca a este ritmo';
  if (d === null || d === undefined) return '—';
  if (!isFinite(d)) return 'nunca a este ritmo';
  if (d > 730) return `${(d / 365).toFixed(1)} años`;
  if (d < 1) return 'menos de un día';
  return `${Math.round(d)} días`;
}
const fecha = (t) => t ? new Date(t * 1000).toLocaleString() : '—';
function tabla(tb, cols, filas) {
  tb.innerHTML = '';
  const thead = tb.createTHead().insertRow();
  cols.forEach((c) => { const th = el('th', c.n ? 'n' : '', c.t); thead.appendChild(th); });
  const body = tb.createTBody();
  if (!filas.length) {
    const td = body.insertRow().insertCell();
    td.colSpan = cols.length; td.className = 'note'; td.textContent = 'sin datos todavía';
    return;
  }
  filas.forEach((f) => {
    const tr = body.insertRow();
    cols.forEach((c) => { const td = tr.insertCell();
      if (c.n) td.className = 'n'; td.textContent = c.v(f); });
  });
}

// -- pestañas --------------------------------------------------------------
document.querySelectorAll('nav button').forEach((b) => b.onclick = () => {
  document.querySelectorAll('nav button').forEach((x) => x.classList.toggle('on', x === b));
  document.querySelectorAll('section').forEach((s) =>
    s.classList.toggle('on', s.id === b.dataset.tab));
  if (b.dataset.tab === 'purga') cargarPurga();
  if (b.dataset.tab === 'eventos' && !EV.items.length) cargarEventos();
  if (b.dataset.tab === 'share') explorar('');
  if (b.dataset.tab === 'dropbox') cargarDropbox();
  if (b.dataset.tab === 'informe') cargarInforme();
  if (b.dataset.tab === 'simulador') simular();
});

// -- resumen ---------------------------------------------------------------
function stat(k, v, n) {
  const d = el('div', 'stat');
  d.appendChild(el('div', 'v', v));
  d.appendChild(el('div', 'k', k));
  if (n) d.appendChild(el('div', 'n', n));
  return d;
}

async function cargarEstado() {
  const C = window.FVCharts;
  let s;
  try { s = await api('/api/status'); }
  catch (e) { $('#salud').innerHTML = `<span class="dot bad"></span>sin servicio: ${e.message}`; return; }

  const m = s.mqtt, c = s.counters;
  const desde = m.last_message_at ? Math.round(Date.now() / 1000 - m.last_message_at) : null;
  // El silencio no es un síntoma: el ritmo de eventos varía muchísimo según la
  // hora. La salud la dice la conexión, no que lleguen mensajes.
  const h = s.health;
  const punto = { ok: 'ok', advertencia: 'warn', problema: 'bad' }[h.state] || 'warn';
  $('#salud').innerHTML = `<span class="dot ${punto}"></span><b id="salud-motivo"></b> · ` +
    (m.connected ? 'MQTT conectado' : 'MQTT caído') +
    (desde !== null ? ` · último mensaje hace ${desde}s` : ' · aún sin mensajes') +
    (s.dry_run ? ' · <b>SIMULACIÓN</b>' : '');

  $('#salud-motivo').textContent = h.state === 'ok' ? 'Todo en orden'
    : h.state === 'arrancando' ? 'Arrancando'
      : `${h.state === 'problema' ? 'Problema' : 'Advertencia'}: ${h.reason}`;

  // Los motivos vienen calculados al momento; de los avisos solo se añade lo que
  // no es una avería, porque esos se refrescan cada medio minuto.
  pintarAvisos(h.issues.map((i) => ({ ...i,
    severity: i.level === 'problema' ? 'grave' : 'aviso' }))
    .concat((s.alerts || []).filter((a) => a.key === 'purga_cerca')));
  pintarFallidos(s.failures);

  const g = $('#estado'); g.innerHTML = '';
  g.appendChild(stat('eventos procesados', c.processed,
    `${c.skipped} sin vídeo · ${c.errors} con error`));
  g.appendChild(stat('archivado (sesión)', bytes(c.archived_bytes)));
  g.appendChild(stat('en el archivo', `${s.totals.files} ficheros`, bytes(s.totals.bytes)));
  g.appendChild(stat('cola', s.queue, `${s.workers} trabajadores`));
  g.appendChild(stat('por evento', `${c.median_seconds}s`, 'mediana'));
  g.appendChild(stat('huecos', c.gaps,
    c.gaps ? `${(c.gap_seconds || 0).toFixed(0)}s en total que Frigate ya no tenía`
           : 'grabación completa'));

  // -- series por hora
  try {
    const se = await api('/api/metrics/series?hours=24');
    const p = se.points;
    const evs = p.map((x) => ({ t: x.t, v: x.events }));
    const bys = p.map((x) => ({ t: x.t, v: x.bytes }));
    const totalEv = evs.reduce((a, x) => a + x.v, 0);
    const totalBy = bys.reduce((a, x) => a + x.v, 0);

    $('#ev-h-valor').innerHTML = `${totalEv}<span class="unit">en 24 h</span>`;
    // Cuando el servicio lleva poco tiempo, casi todo el gráfico son horas
    // anteriores a su arranque. Decirlo evita leerlas como "no pasó nada".
    const conDatos = p.filter((x) => x.events > 0 || x.bytes > 0).length;
    const aviso = conDatos < 4 ? ` · solo ${conDatos} h con datos` : '';
    $('#ev-h-sub').textContent = `pico ${Math.max(...evs.map((x) => x.v), 0)}/h${aviso}`;
    $('#ev-h-chart').replaceChildren(C.barras(evs, { color: 'var(--accent)' }));

    $('#by-h-valor').innerHTML = `${bytes(totalBy)}<span class="unit">en 24 h</span>`;
    $('#by-h-sub').textContent = `${bytes(totalBy / 24)}/h de media`;
    $('#by-h-chart').replaceChildren(C.barras(bys, {
      color: '#22c55e', formato: bytes,
    }));
  } catch (_) {}

  // -- ocupación y reparto
  const f = await api('/api/forecast').catch(() => null);
  if (f) {
    $('#ocupacion').replaceChildren(C.ocupacion(f.used_bytes, f.quota_bytes, { formato: bytes }));
    const v = el('div', 'verdict' + (f.binding === 'espacio' ? ' warn' : ''));
    const porTiempo = f.days_until_age_unreachable ? 'nunca a este ritmo'
      : 'en ' + dias(f.days_until_age);
    const porEspacio = f.days_until_quota_unreachable ? 'nunca a este ritmo'
      : 'en ' + dias(f.days_until_quota);
    v.innerHTML = `Manda el <b>${f.binding}</b>: la purga empezará en `
      + `<b>${dias(f.days, f.days_unreachable)}</b>. Por tiempo vencería ${porTiempo}; `
      + `por espacio, ${porEspacio}.`;
    v.style.marginTop = '14px';
    $('#ocupacion').appendChild(v);
    $('#ocup-sub').textContent = s.disk
      ? `disco: ${bytes(s.disk.free)} libres de ${bytes(s.disk.total)}` : '';
  }

  try {
    const cam = await api('/api/metrics/cameras?days=7');
    const partes = cam.cameras.map((x) => ({ label: x.camera, value: x.bytes }));
    $('#ocup-stack').replaceChildren(C.apilada(partes, { formato: bytes }));
    const ley = $('#ocup-leyenda'); ley.innerHTML = '';
    cam.cameras.forEach((x) => {
      const chip = el('span', 'chip');
      chip.innerHTML = `<i class="dot-cam" style="background:${C.colorDe(x.camera)}"></i>`
        + `${x.camera} <span class="dim">${bytes(x.bytes)}</span>`;
      ley.appendChild(chip);
    });

    tabla($('#camaras'), [
      { t: 'cámara', v: (r) => r.camera },
      { t: 'eventos', n: 1, v: (r) => r.events },
      { t: 'con vídeo', n: 1, v: (r) => r.with_video },
      { t: 'ocupa', n: 1, v: (r) => bytes(r.bytes) },
      { t: '% del total', n: 1, v: (r) => `${(r.share * 100).toFixed(1)} %` },
      { t: 'ritmo', n: 1, v: (r) => `${bytes(r.bytes_per_hour)}/h` },
    ], cam.cameras);
    // Punto de color delante del nombre, como en la barra apilada.
    const tb = $('#camaras').tBodies[0];
    if (tb) Array.from(tb.rows).forEach((tr, i) => {
      const x = cam.cameras[i];
      if (!x) return;
      tr.cells[0].innerHTML =
        `<i class="dot-cam" style="background:${C.colorDe(x.camera)}"></i>${x.camera}`;
    });
  } catch (_) {}

  // -- dropbox
  const d = s.dropbox || {};
  const dr = $('#dbx-resumen'); dr.innerHTML = '';
  if (!d.configured) {
    dr.appendChild(el('p', 'note', 'Sin autorizar. La copia fuera de casa está desactivada.'));
  } else {
    const gg = el('div', 'grid');
    gg.appendChild(stat('subido', `${d.files} ficheros`, bytes(d.bytes)));
    gg.appendChild(stat('en cola', d.pending, d.stuck ? `${d.stuck} atascados` : 'al día'));
    gg.appendChild(stat('retención', `${d.retention_days} días`, d.remote_root));
    if (d.workers) gg.appendChild(stat('subidas a la vez', d.workers,
      d.workers < d.max_workers
        ? `bajado de ${d.max_workers}: Dropbox pidió calma`
        : 'al máximo configurado'));
    dr.appendChild(gg);
    if (d.space) {
      dr.appendChild(el('p', 'note', 'Espacio en Dropbox'));
      dr.appendChild(C.ocupacion(d.space.used, d.space.allocated, { formato: bytes }));
    }
    if (d.needs_authorization) {
      dr.appendChild(el('div', 'verdict bad', d.last_error || 'hay que reautorizar'));
    }
  }

  // -- salud
  const sd = $('#salud-detalle'); sd.innerHTML = '';
  const filas = [
    ['MQTT', m.connected ? 'conectado' : 'CAÍDO', `${m.messages} mensajes · ${m.events} eventos cerrados`],
    ['Cola de archivado', `${s.queue} en espera`, `${s.workers} trabajadores`],
    ['Aplazados por cola llena', c.dropped, c.dropped ? 'el archivado no da abasto' : ''],
    ['Carpeta de Frigate', s.share.ok ? 'responde' : 'NO RESPONDE', s.share.error || ''],
    ['Escritura en el NAS', s.nas.ok ? 'bien' : 'FALLA', s.nas.error || ''],
    ['Vídeos sin sincronizar', s.failures.total,
      s.failures.reviewed ? `${s.failures.reviewed} revisados` : ''],
    ['Errores', c.errors, (c.last_error || '').slice(0, 80)],
    ['En marcha desde hace', dias(s.uptime / 86400), ''],
  ];
  if (s.last_purge && s.last_purge.at) {
    filas.push(['Última purga', `${s.last_purge.deleted} borrados`,
      `${bytes(s.last_purge.bytes_freed || 0)} · ${fecha(s.last_purge.at)}`]);
  }
  const t = document.createElement('table');
  tabla(t, [
    { t: 'qué', v: (r) => r[0] },
    { t: 'estado', v: (r) => String(r[1]) },
    { t: 'detalle', v: (r) => r[2] },
  ], filas);
  sd.appendChild(t);
  $('#salud-sub').textContent = c.errors ? `${c.errors} errores` : 'sin errores';

  const met = await api('/api/metrics?days=7').catch(() => null);
  if (met) {
    tabla($('#motivos'), [
      { t: 'motivo', v: (r) => r.reason || '—' },
      { t: 'eventos', n: 1, v: (r) => r.n },
    ], met.skip_reasons);
  }
}

// -- simulador -------------------------------------------------------------
let CAMARAS = [], estadoCam = {}, cfgActual = null;

function pintarChips() {
  const c = $('#sim-camaras'); c.innerHTML = '';
  CAMARAS.forEach((cam) => {
    const on = estadoCam[cam] !== false;
    const chip = el('div', 'chip ' + (on ? 'on' : 'off'), cam);
    chip.onclick = () => { estadoCam[cam] = !on; pintarChips(); simular(); };
    c.appendChild(chip);
  });
  if (!CAMARAS.length) c.appendChild(el('span', 'note', 'aún no se ha visto ninguna cámara'));
}

function filtroDeUI() {
  return {
    enabled: CAMARAS.some((c) => estadoCam[c] !== false),
    exclude_cameras: CAMARAS.filter((c) => estadoCam[c] === false),
    cameras: [], labels: [],
    min_score: Number($('#sim-score').value) || 0,
    min_duration: Number($('#sim-mindur').value) || 0,
    max_duration: 0, hours: [],
  };
}

let simPend = null;
let simN = 0;
function simular() {
  clearTimeout(simPend);
  // Estimar sobre el histórico tarda varios segundos. Sin avisar, se queda el
  // resultado anterior y parece que tocar el filtro no ha hecho nada.
  $('#veredicto').textContent = 'calculando…';
  $('#veredicto').className = 'verdict';
  simPend = setTimeout(async () => {
    const mio = ++simN;
    const snap = $('#sim-snap').value;
    let r;
    try {
      r = await post('/api/simulate', {
        filter: filtroDeUI(),
        keep_snapshots: snap !== 'none',
        keep_clean_copies: snap === 'both',
        window_days: 7,
        max_bytes: Math.round((Number($('#sim-tope').value) || 3072) * GIB),
      });
    } catch (e) {
      if (mio === simN) $('#veredicto').textContent = `no se pudo simular: ${e.message}`;
      return;
    }
    // Si mientras venía esta respuesta se tocó otro filtro, la que llega tarde
    // se descarta: pintarla mostraría un número que ya no corresponde.
    if (mio !== simN) return;

    const inalcanzable = r.days_until_quota_unreachable;
    const dur = r.days_until_quota;
    const v = $('#veredicto');
    v.className = 'verdict' + (inalcanzable ? '' : dur < 30 ? ' bad' : dur < 90 ? ' warn' : '');
    v.innerHTML = `<b>${bytes(r.total_bytes_per_day)}/día</b> · ` +
      `<b>${Math.round(r.selected_per_day)}</b> vídeos al día de ` +
      `${Math.round(r.events_per_day)} eventos · el tope dura <b>${dias(dur)}</b>`;

    const g = $('#sim-cifras'); g.innerHTML = '';
    g.appendChild(stat('vídeo', bytes(r.video_bytes_per_day) + '/día'));
    g.appendChild(stat('imágenes', bytes(r.snapshot_bytes_per_day) + '/día'));
    g.appendChild(stat('retención alcanzable', dias(dur, inalcanzable),
      (!inalcanzable && dur < r.retention_days)
        ? `no llegarás a los ${r.retention_days} días configurados` : ''));
    g.appendChild(stat('muestra', `${r.sample_events} eventos`,
      `${(r.days_observed * 24).toFixed(1)} h observadas` +
      (r.measured ? '' : ' · tamaños estimados, aún sin medir')));

    const filas = Object.entries(r.by_camera).map(([k, x]) => ({ cam: k, ...x }));
    filas.sort((a, b) => b.video_bytes - a.video_bytes);
    tabla($('#sim-tabla'), [
      { t: 'cámara', v: (f) => f.cam },
      { t: 'eventos/día', n: 1, v: (f) => Math.round(f.events_per_day || 0) },
      { t: 'con vídeo', n: 1, v: (f) => Math.round(f.selected_per_day || 0) },
      { t: 'vídeo/día', n: 1, v: (f) => bytes(f.video_bytes) },
      { t: 'imágenes/día', n: 1, v: (f) => bytes(f.snapshot_bytes) },
    ], filas);
  }, 180);
}

['#sim-mindur', '#sim-score', '#sim-tope', '#sim-snap'].forEach(
  (s) => $(s).addEventListener('input', simular));

$('#sim-aplicar').onclick = async () => {
  if (!cfgActual) return;
  const snap = $('#sim-snap').value;
  try {
    await put('/api/config', {
      retention_days_nas: cfgActual.retention_days_nas,
      retention_days_dropbox: cfgActual.retention_days_dropbox,
      max_bytes_nas: Math.round((Number($('#sim-tope').value) || 3072) * GIB),
      pre_padding: cfgActual.pre_padding, post_padding: cfgActual.post_padding,
      settle_delay: cfgActual.settle_delay,
      keep_snapshots: snap !== 'none', keep_clean_copies: snap === 'both',
      filter: filtroDeUI(),
    });
    await cargarConfig();
    alert('Filtros aplicados. Afectan a los eventos que lleguen a partir de ahora.');
  } catch (e) { alert(`No se pudo aplicar: ${e.message}`); }
};

// -- ajustes ---------------------------------------------------------------
const UMBRALES = ['many', 'percent', 'percent_min', 'burst', 'burst_minutes'];

async function cargarConfig() {
  const c = await api('/api/config');
  cfgActual = c;
  $('#cfg-nas').value = c.retention_days_nas;
  $('#cfg-dbx').value = c.retention_days_dropbox;
  $('#cfg-tope').value = Math.round(c.max_bytes_nas / GIB);
  $('#cfg-pre').value = c.pre_padding;
  $('#cfg-post').value = c.post_padding;
  $('#cfg-settle').value = c.settle_delay;
  $('#cfg-snap').checked = c.keep_snapshots;
  $('#cfg-clean').checked = c.keep_clean_copies;
  UMBRALES.forEach((k) => { $(`#cfg-h-${k}`).value = c.health[k]; });
  if (!$('#sim-tope').value) $('#sim-tope').value = Math.round(c.max_bytes_nas / GIB);
  $('#sim-snap').value = c.keep_clean_copies ? 'both' : c.keep_snapshots ? 'jpg' : 'none';
  (c.filter.exclude_cameras || []).forEach((cam) => { estadoCam[cam] = false; });

  tabla($('#cfg-conn'), [
    { t: 'qué', v: (r) => r.k }, { t: 'valor', v: (r) => r.v },
  ], [
    { k: 'servidor SMB', v: `${c.smb_host} / ${c.smb_share}` },
    { k: 'raíz de Frigate', v: c.frigate_root },
    { k: 'broker MQTT', v: `${c.mqtt_host} · ${c.mqtt_topic}` },
    { k: 'archivo', v: c.archive_dir },
  ]);
}

function avisoRetencion() {
  const nas = Number($('#cfg-nas').value), dbx = Number($('#cfg-dbx').value);
  const malo = dbx >= nas;
  $('#cfg-aviso').style.color = malo ? 'var(--bad)' : '';
  $('#cfg-aviso').textContent = malo
    ? `Dropbox (${dbx} d) debe retener MENOS que el NAS (${nas} d).`
    : 'Dropbox debe retener siempre menos que el NAS. Con esa regla el NAS nunca '
      + 'puede purgar algo que solo estuviera en la nube.';
  $('#cfg-guardar').disabled = $('#cfg-guardar2').disabled = malo;
}
['#cfg-nas', '#cfg-dbx'].forEach((s) => $(s).addEventListener('input', avisoRetencion));

async function guardarConfig(donde) {
  donde.textContent = 'guardando…';
  try {
    await put('/api/config', {
      retention_days_nas: Number($('#cfg-nas').value),
      retention_days_dropbox: Number($('#cfg-dbx').value),
      max_bytes_nas: Math.round(Number($('#cfg-tope').value) * GIB),
      pre_padding: Number($('#cfg-pre').value),
      post_padding: Number($('#cfg-post').value),
      settle_delay: Number($('#cfg-settle').value),
      keep_snapshots: $('#cfg-snap').checked,
      keep_clean_copies: $('#cfg-clean').checked,
      filter: cfgActual.filter,
      health: Object.fromEntries(UMBRALES.map((k) => [k, Number($(`#cfg-h-${k}`).value)])),
    });
    donde.textContent = 'guardado';
    await cargarConfig(); cargarEstado();
  } catch (e) { donde.textContent = `error: ${e.message}`; }
}
$('#cfg-guardar').onclick = () => guardarConfig($('#cfg-estado'));
$('#cfg-guardar2').onclick = () => guardarConfig($('#cfg-estado2'));

// -- purga -----------------------------------------------------------------
let planActual = null;

async function cargarPurga() {
  $('#purga-resumen').textContent = 'calculando…';
  try {
    const p = await post('/api/purge', { apply: false });
    planActual = p;
    const d = $('#purga-resumen'); d.innerHTML = '';
    if (!p.planned && !p.missing) {
      d.appendChild(el('div', '', 'No hay nada que purgar.'));
      $('#purga-apply').disabled = true;
    } else {
      const motivos = Object.entries(p.by_reason).map(([k, v]) => `${v} por ${k}`).join(', ');
      d.appendChild(el('div', 'verdict warn',
        `Se borrarían ${p.planned} ficheros (${motivos}) y se liberarían ${bytes(p.bytes)}.`));
      $('#purga-apply').disabled = p.planned === 0;
    }
    if (p.unsafe) d.appendChild(el('p', 'note',
      `${p.unsafe} ruta(s) registradas caen fuera del archivo; no se tocan.`));
    if (p.missing) d.appendChild(el('p', 'note',
      `${p.missing} fichero(s) ya no estaban en disco; se cerrará su registro.`));
    d.appendChild(el('p', 'note', `Corte: anterior a ${fecha(p.cutoff)}.`));

    tabla($('#purga-tabla'), [
      { t: 'motivo', v: (r) => r.reason },
      { t: 'fecha del suceso', v: (r) => fecha(r.event_time) },
      { t: 'tamaño', n: 1, v: (r) => bytes(r.size) },
      { t: 'ruta', v: (r) => r.path },
    ], p.sample || []);
  } catch (e) { $('#purga-resumen').textContent = `error: ${e.message}`; }

  try {
    const r = await api('/api/reconcile');
    const d = $('#reconcile'); d.innerHTML = '';
    d.appendChild(el('div', '',
      `${r.on_disk} ficheros en disco (${bytes(r.disk_bytes)}) · ` +
      `${r.registered} registrados (${bytes(r.registered_bytes)})`));
    if (r.orphans.length) d.appendChild(el('p', 'note',
      `${r.orphans.length} huérfano(s), ${bytes(r.orphan_bytes)}: ocupan espacio que el ` +
      `purgador no puede reclamar, porque solo borra lo que tiene registrado.`));
    if (r.ghosts.length) d.appendChild(el('p', 'note',
      `${r.ghosts.length} registro(s) sin fichero en disco.`));
    if (!r.orphans.length && !r.ghosts.length)
      d.appendChild(el('p', 'note', 'El disco y el registro coinciden.'));
  } catch (e) { $('#reconcile').textContent = `error: ${e.message}`; }
}

$('#purga-sim').onclick = cargarPurga;
$('#purga-apply').onclick = async () => {
  if (!planActual) return;
  // Bajar una retención puede volver purgables miles de ficheros de golpe: se
  // confirma con las cifras delante.
  if (!confirm(`Se borrarán ${planActual.planned} ficheros y se liberarán `
    + `${bytes(planActual.bytes)}.\n\nEsto no se puede deshacer. ¿Continuar?`)) return;
  try {
    const r = await post('/api/purge', { apply: true });
    alert(`Borrados ${r.deleted} de ${r.planned} planeados. Liberado ${bytes(r.bytes_freed)}.`);
    cargarPurga(); cargarEstado();
  } catch (e) { alert(`Error: ${e.message}`); }
};

// -- avisos e informe ------------------------------------------------------
function pintarAvisos(lista) {
  const c = $('#avisos'); c.innerHTML = '';
  if (!lista || !lista.length) return;
  lista.forEach((a) => {
    const v = el('div', 'verdict ' + (a.severity === 'grave' ? 'bad' : 'warn'));
    // Con textContent: el detalle puede traer el error tal cual lo dio otro.
    v.append(el('b', '', a.title), ` — ${a.detail}`);
    v.style.marginBottom = '10px';
    c.appendChild(v);
  });
}

// -- vídeos sin sincronizar ------------------------------------------------
let fallidosOcupado = false;       // no repintar mientras se pulsa un botón

async function accionFallidos(ruta, cuerpo, hecho) {
  const e = $('#fallidos-estado');
  fallidosOcupado = true;
  e.textContent = 'un momento…';
  try {
    const r = await post(ruta, cuerpo);
    e.textContent = hecho(r);
  } catch (err) { e.textContent = `error: ${err.message}`; }
  fallidosOcupado = false;
  cargarEstado();
}
const reintentados = (r) => `${r.requeued} de vuelta en la cola`;
const revisados = (r) => `${r.changed} actualizado(s)`;

async function pintarFallidos(f) {
  $('#fallidos-card').hidden = !f.total;
  if (!f.total || fallidosOcupado) return;
  $('#fallidos-sub').textContent = f.reviewed
    ? `${f.unreviewed} sin revisar · ${f.reviewed} revisados` : `${f.total}`;
  $('#fallidos-revisar').disabled = !f.unreviewed;

  let d;
  try { d = await api('/api/failures'); } catch (_) { return; }
  if (fallidosOcupado) return;
  const tb = $('#fallidos'); tb.innerHTML = '';
  const cab = tb.createTHead().insertRow();
  ['vídeo', 'cámara', 'fecha', 'destino', 'intentos', 'último error', 'estado', '']
    .forEach((t) => cab.appendChild(el('th', t === 'intentos' ? 'n' : '', t)));
  const cuerpo = tb.createTBody();
  d.items.forEach((x) => {
    const tr = cuerpo.insertRow();
    if (x.reviewed_at) tr.style.opacity = '.6';
    const celda = (t, cls) => { const td = tr.insertCell();
      if (cls) td.className = cls; td.textContent = t; return td; };
    celda(x.name ? x.name.split('/').pop() : x.event_id, 'mono').title = x.name || x.event_id;
    celda(x.camera || '—');
    celda(fecha(x.event_time));
    celda(x.dest === 'dropbox' ? 'Dropbox' : 'NAS');
    celda(x.attempts, 'n');
    celda(x.error || '—').style.minWidth = '220px';
    celda(x.retry_at ? 'reintentando' : x.reviewed_at ? 'revisado' : 'sin revisar');
    const b = el('div', 'row'); tr.insertCell().appendChild(b);
    const re = el('button', 'ghost', 'Reintentar');
    re.disabled = !!x.retry_at;
    re.onclick = () => accionFallidos('/api/failures/retry', { ids: [x.id] }, reintentados);
    const rv = el('button', 'ghost', x.reviewed_at ? 'Quitar revisado' : 'Revisado');
    rv.onclick = () => accionFallidos('/api/failures/review',
      { ids: [x.id], reviewed: !x.reviewed_at }, revisados);
    b.append(re, rv);
  });
}
$('#fallidos-reintentar').onclick = () =>
  accionFallidos('/api/failures/retry', {}, reintentados);
$('#fallidos-revisar').onclick = () =>
  accionFallidos('/api/failures/review', { reviewed: true }, revisados);

async function cargarInforme() {
  const C = window.FVCharts;
  const dias = Number($('#inf-dias').value);
  let r;
  try { r = await api(`/api/report?days=${dias}`); }
  catch (e) { $('#inf-veredicto').textContent = `error: ${e.message}`; return; }

  $('#inf-veredicto').textContent = r.verdict;
  $('#inf-sub').textContent = r.observed_days < r.days * 0.8
    ? `solo ${r.observed_days.toFixed(1)} días observados` : '';

  const g = $('#inf-cifras'); g.innerHTML = '';
  g.appendChild(stat('eventos vistos', r.events, `${r.with_video} con vídeo`));
  g.appendChild(stat('archivado', bytes(r.bytes), `${r.files} ficheros · ${r.videos} vídeos`));
  g.appendChild(stat('ritmo', `${bytes(r.bytes_per_day)}/día`));
  g.appendChild(stat('a Dropbox', bytes(r.to_dropbox.bytes), `${r.to_dropbox.files} ficheros`));
  if (r.purged.files) g.appendChild(stat('purgado', bytes(r.purged.bytes),
    `${r.purged.files} ficheros`));
  if (r.with_gaps) g.appendChild(stat('con huecos', r.with_gaps,
    'vídeos a los que les faltaba grabación'));

  const pts = r.by_day.map((d) => ({ t: Date.parse(d.dia) / 1000, v: d.bytes }));
  $('#inf-chart').replaceChildren(C.barras(pts, { color: '#22c55e', formato: bytes, alto: 110 }));

  tabla($('#inf-camaras'), [
    { t: 'cámara', v: (x) => x.camera },
    { t: 'eventos', n: 1, v: (x) => x.eventos },
    { t: 'ocupa', n: 1, v: (x) => bytes(x.bytes) },
  ], r.by_camera);
  const tb = $('#inf-camaras').tBodies[0];
  if (tb) Array.from(tb.rows).forEach((tr, i) => {
    const x = r.by_camera[i];
    if (x) tr.cells[0].innerHTML =
      `<i class="dot-cam" style="background:${C.colorDe(x.camera)}"></i>${x.camera}`;
  });

  try {
    const al = await api('/api/alerts');
    tabla($('#inf-avisos'), [
      { t: 'cuándo', v: (a) => fecha(a.at) },
      { t: 'estado', v: (a) => a.active ? 'activo' : 'resuelto' },
      { t: 'aviso', v: (a) => a.title },
      { t: 'detalle', v: (a) => a.detail },
    ], al.history.slice().reverse());
  } catch (_) {}
}

$('#inf-dias').onchange = cargarInforme;
$('#inf-copiar').onclick = async () => {
  const dias = Number($('#inf-dias').value);
  const t = await fetch(`/api/report?days=${dias}&fmt=text`).then((r) => r.text());
  try {
    await navigator.clipboard.writeText(t);
    $('#inf-sub').textContent = 'copiado al portapapeles';
  } catch (_) {
    // El portapapeles necesita contexto seguro; sin él, se muestra para copiar a mano.
    const p = el('pre', '', t);
    p.style.marginTop = '12px';
    $('#inf-veredicto').after(p);
  }
};

// -- dropbox ---------------------------------------------------------------
async function cargarDropbox() {
  let d;
  try { d = await api('/api/dropbox/status'); }
  catch (e) { $('#dbx-estado').textContent = `error: ${e.message}`; return; }

  const g = $('#dbx-estado'); g.innerHTML = '';
  g.appendChild(stat('estado', d.configured ? 'autorizado' : 'sin autorizar',
    d.account || ''));
  g.appendChild(stat('en la cola', d.pending, d.stuck ? `${d.stuck} atascados` : ''));
  g.appendChild(stat('subido', `${d.files} ficheros`, bytes(d.bytes)));
  g.appendChild(stat('retención', `${d.retention_days} días`, d.remote_root));
  if (d.space) {
    const pct = d.space.allocated ? 100 * d.space.used / d.space.allocated : 0;
    g.appendChild(stat('espacio en Dropbox', bytes(d.space.used),
      `de ${bytes(d.space.allocated)} (${pct.toFixed(1)} %)`));
  }
  if (d.last_upload && d.last_upload.at) {
    g.appendChild(stat('última tanda', `${d.last_upload.uploaded} subidos`,
      `${bytes(d.last_upload.bytes)} · ${fecha(d.last_upload.at)}`));
  }

  const av = $('#dbx-aviso'); av.innerHTML = '';
  if (d.paused_until > Date.now() / 1000) {
    av.appendChild(el('div', 'verdict warn',
      `Dropbox pidió esperar; se reanuda ${fecha(d.paused_until)}.`));
  }
  if (d.needs_authorization) {
    const v = el('div', 'verdict bad');
    v.innerHTML = '<b>Hay que arreglar los permisos de la app.</b> ' +
      (d.last_error || '') + '<br>Nada se ha marcado como fallido: la cola espera intacta.';
    av.appendChild(v);
  }
  if (d.stuck) {
    av.appendChild(el('p', 'note',
      `${d.stuck} fichero(s) agotaron sus reintentos y salieron de la cola para no ` +
      `bloquear a los de detrás. Están en Resumen, con su motivo; también puedes devolverlos con "Reintentar los atascados".`));
  }
  const t = d.trend || {};
  if (t.known) {
    const p = el('p', 'note');
    if (t.draining === true) {
      const h = Math.round(t.minutes_to_empty / 60);
      p.textContent = `Subiendo ${t.uploads_per_min}/min: la cola se vacía en `
        + (h >= 2 ? `unas ${h} horas.` : `${t.minutes_to_empty} minutos.`);
    } else if (t.draining === false) {
      const v = el('div', 'verdict bad');
      v.innerHTML = `<b>La cola crece.</b> ${t.warning} `
        + `Entran ${Math.abs(t.queue_change_per_min)} ficheros/min más de los que salen: `
        + `aprieta los filtros o sube menos cámaras a Dropbox.`;
      av.appendChild(v);
    } else {
      p.textContent = `Subiendo ${t.uploads_per_min}/min: la cola se mantiene estable.`;
    }
    if (p.textContent) av.appendChild(p);
  }
  if (d.last_error) av.appendChild(el('p', 'note', `Último error: ${d.last_error}`));

  $('#dbx-auth').style.display = d.configured ? 'none' : '';
  $('#dbx-gestion').style.display = d.configured ? '' : 'none';
}

$('#dbx-url').onclick = async () => {
  const key = $('#dbx-key').value.trim();
  if (!key) { $('#dbx-auth-estado').textContent = 'Falta la App key.'; return; }
  try {
    const r = await post('/api/dropbox/auth-url', { app_key: key });
    $('#dbx-enlace').href = r.url;
    $('#dbx-paso2').style.display = '';
    $('#dbx-auth-estado').textContent = '';
  } catch (e) { $('#dbx-auth-estado').textContent = `error: ${e.message}`; }
};

$('#dbx-confirmar').onclick = async () => {
  $('#dbx-auth-estado').textContent = 'confirmando…';
  try {
    await post('/api/dropbox/authorize', {
      app_key: $('#dbx-key').value.trim(), code: $('#dbx-code').value.trim(),
    });
    $('#dbx-auth-estado').textContent = 'autorizado';
    $('#dbx-code').value = '';
    cargarDropbox();
  } catch (e) { $('#dbx-auth-estado').textContent = `error: ${e.message}`; }
};

$('#dbx-olvidar').onclick = async () => {
  if (!confirm('Se olvidará la autorización. Lo ya subido a Dropbox no se toca.')) return;
  await post('/api/dropbox/forget');
  cargarDropbox();
};

$('#dbx-subir').onclick = async () => {
  $('#dbx-accion').textContent = 'subiendo…';
  try {
    const r = await post('/api/dropbox/upload-now');
    $('#dbx-accion').textContent =
      `subidos ${r.uploaded} (${bytes(r.bytes)}), ${r.skipped} omitidos, ${r.failed} con error`
      + (r.errors.length ? ` — ${r.errors[0]}` : '');
    cargarDropbox();
  } catch (e) { $('#dbx-accion').textContent = `error: ${e.message}`; }
};

$('#dbx-reintentar').onclick = async () => {
  const r = await post('/api/dropbox/retry');
  $('#dbx-accion').textContent = `${r.requeued} fichero(s) devueltos a la cola`;
  cargarDropbox();
};

$('#dbx-purgar').onclick = async () => {
  const r = await post('/api/dropbox/purge', { apply: false });
  $('#dbx-accion').textContent = r.deleted
    ? `se borrarían ${r.deleted} ficheros de Dropbox (${bytes(r.bytes)})`
    : 'no hay nada vencido en Dropbox';
};

$('#dbx-purgar-ya').onclick = async () => {
  const p = await post('/api/dropbox/purge', { apply: false });
  if (!p.deleted) { $('#dbx-accion').textContent = 'no hay nada vencido en Dropbox'; return; }
  if (!confirm(`Se borrarán ${p.deleted} ficheros de Dropbox (${bytes(p.bytes)}).\n\n`
    + `Seguirán en el NAS hasta que venzan allí. ¿Continuar?`)) return;
  const r = await post('/api/dropbox/purge', { apply: true });
  $('#dbx-accion').textContent = `borrados ${r.deleted} de Dropbox (${bytes(r.bytes)})`;
  cargarDropbox();
};

// -- eventos ---------------------------------------------------------------
let EV = { items: [], cursor: '', cargando: false, vista: 'galeria', fin: false };

function leerFiltros() {
  const val = (id) => $(id).value.trim();
  const ts = (id) => { const v = val(id); return v ? Date.parse(v) / 1000 : null; };
  const activos = (cont) => [...document.querySelectorAll(`${cont} .chip.on`)]
    .map((c) => c.dataset.v);
  const p = new URLSearchParams();
  const desde = ts('#fl-desde'), hasta = ts('#fl-hasta');
  if (desde) p.set('since', desde);
  if (hasta) p.set('until', hasta);
  const cams = activos('#fl-camaras'), labs = activos('#fl-etiquetas'),
        hrs = activos('#fl-horas');
  if (cams.length) p.set('cameras', cams.join(','));
  if (labs.length) p.set('labels', labs.join(','));
  if (hrs.length) p.set('hours', hrs.join(','));
  if (val('#fl-durmin')) p.set('min_duration', val('#fl-durmin'));
  if (val('#fl-durmax')) p.set('max_duration', val('#fl-durmax'));
  if (val('#fl-video')) p.set('with_video', val('#fl-video'));
  if (val('#fl-huecos')) p.set('with_gaps', val('#fl-huecos'));
  if ($('#fl-marcados').checked) p.set('starred', 'true');
  p.set('order', val('#fl-orden') || 'desc');
  return p;
}

// La carga perezosa la hace el navegador con `loading="lazy"`. Se intentó con
// un IntersectionObserver para pedirlas en tandas más cortas, pero no dispara
// sobre elementos pintados dentro de una sección oculta —que es justo el caso
// aquí, porque la pestaña se rellena antes de mostrarse— y las imágenes se
// quedaban sin pedir. La concurrencia se limita en el servidor, que es donde
// importa: allí es donde compiten con el archivado.
// Un hueco de décimas se veía como "-0s", que no dice nada. Por debajo de diez
// segundos se muestra el decimal, que es donde la diferencia importa: no es lo
// mismo que falte medio segundo de margen que ocho.
function faltan(seg) {
  const s = seg || 0;
  // Un hueco de milisegundos es el redondeo de los segmentos, no grabación que
  // falte: se marca, pero sin fingir una precisión que no significa nada.
  if (s < 0.1) return '<0,1s';
  return s < 10 ? `${s.toFixed(1)}s` : `${Math.round(s)}s`;
}

function tarjeta(e, indice = 99) {
  const d = el('div', 'ev');
  const dur = (e.duration || 0).toFixed(0);
  const hora = new Date(e.start_time * 1000).toLocaleString([], {
    day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
    second: '2-digit' });
  // El snapshot primero: pesa menos de leer que el MP4 entero.
  const thumb = e.snapshot_id || e.video_id;
  d.innerHTML = `
    <div class="miniatura">
      ${thumb ? `<img loading="${indice < 12 ? 'eager' : 'lazy'}"
                     src="/api/thumb/${thumb}" alt="">` : ''}
      ${e.starred ? '<span class="estrella">★</span>' : ''}
      <span class="badge">${dur}s</span>
      ${!e.video_id ? '<span class="badge izq sinvideo">sin vídeo</span>'
        : e.gaps ? `<span class="badge izq aviso" title="le faltan ${
            (e.gap_seconds||0).toFixed(1)}s de grabación">-${faltan(e.gap_seconds)}</span>` : ''}
    </div>
    <div class="pie"><b>${e.camera}</b> · ${e.label || '—'}
      <span class="dim">${hora}</span></div>`;
  d.onclick = () => abrirEvento(e);
  return d;
}

function abrirEvento(e) {
  window.FVViewer.abrir(e, {
    lista: EV.items,
    // Revisar una tanda no debería obligar a volver a la lista: al llegar al
    // final de lo cargado se pide la página siguiente sin salir del visor.
    onNecesitaMas: async () => { await cargarEventos(true); return true; },
  });
}

function pintarEventos() {
  const g = $('#ev-galeria'), w = $('#ev-tabla-wrap');
  const galeria = EV.vista === 'galeria';
  g.hidden = !galeria; w.hidden = galeria;

  if (!EV.items.length) {
    g.innerHTML = '<div class="vacio">No hay eventos que cumplan estos filtros.</div>';
    $('#ev-tabla').innerHTML = '';
    return;
  }
  if (galeria) {
    // Las primeras doce se piden siempre: la barra de filtros deja la galería
    // por debajo del pliegue, y con todo perezoso no se ve ni una miniatura
    // hasta que alguien hace scroll, que parece que no ha cargado nada.
    g.replaceChildren(...EV.items.map((e, i) => tarjeta(e, i)));
  } else {
    tabla($('#ev-tabla'), [
      { t: '', v: (e) => e.starred ? '★' : '' },
      { t: 'cuándo', v: (e) => new Date(e.start_time * 1000).toLocaleString() },
      { t: 'cámara', v: (e) => e.camera },
      { t: 'etiqueta', v: (e) => e.label || '—' },
      { t: 'dura', n: 1, v: (e) => `${(e.duration || 0).toFixed(0)}s` },
      { t: 'vídeo', v: (e) => e.video_id ? (e.gaps ? `sí (-${(e.gap_seconds||0).toFixed(0)}s)` : 'sí') : 'no' },
      { t: 'ocupa', n: 1, v: (e) => bytes(e.bytes) },
      { t: 'motivo', v: (e) => e.selected ? '' : (e.reason || '') },
    ], EV.items);
    const tb = $('#ev-tabla').tBodies[0];
    if (tb) [...tb.rows].forEach((tr, i) => {
      tr.style.cursor = 'pointer';
      tr.onclick = () => abrirEvento(EV.items[i]);
    });
  }
}

// Cada petición lleva su número. Si mientras vuelve una el usuario ha cambiado
// otro filtro, la que llega tarde se descarta en vez de pintar un resultado que
// ya no corresponde a lo que hay en pantalla.
let peticion = 0;

// Los cambios de filtro se agrupan: pulsar cuatro horas seguidas es una consulta,
// no cuatro. Antes la segunda llegaba mientras la primera seguía en vuelo, se
// descartaba, y la lista se quedaba mostrando el filtro anterior.
let pendiente = null;
function pedirEventos() {
  clearTimeout(pendiente);
  pendiente = setTimeout(() => cargarEventos(false), 250);
}

async function cargarEventos(mas = false) {
  if (mas && (EV.fin || EV.cargando)) return false;
  const mio = ++peticion;
  EV.cargando = true;
  if (!mas) {
    // Contar sobre miles de filas tarda un par de segundos. Sin esto se queda
    // el número anterior en pantalla, y parece que el filtro no ha hecho nada
    // —confunde lo suficiente como para volver a pulsarlo—.
    $('#ev-total').textContent = 'buscando…';
    $('#ev-galeria').style.opacity = '0.45';
  }
  const p = leerFiltros();
  p.set('limit', '30');
  if (mas && EV.cursor) p.set('cursor', EV.cursor);
  try {
    const r = await api(`/api/events?${p}`);
    if (mio !== peticion) return false;      // llegó tarde: hay otra más nueva
    EV.items = mas ? EV.items.concat(r.items) : r.items;
    EV.cursor = r.next_cursor;
    EV.fin = !r.has_more;
    pintarEventos();
    $('#ev-mas').innerHTML = '';
    if (r.has_more) {
      const b = el('button', 'ghost', 'Cargar más');
      b.onclick = () => cargarEventos(true);
      $('#ev-mas').appendChild(b);
    } else if (EV.items.length) {
      $('#ev-mas').appendChild(el('span', 'note', 'no hay más eventos'));
    }
    if (!mas) {
      const c = await api(`/api/events/counts?${p}`).catch(() => null);
      if (mio === peticion) {
        $('#ev-total').textContent = c
          ? `${c.capped ? 'más de ' : ''}${c.events} eventos · ${bytes(c.bytes)}`
          : '';
      }
    }
  } catch (e) {
    if (mio === peticion) {
      $('#ev-galeria').innerHTML = `<div class="vacio">error: ${e.message}</div>`;
    }
  }
  if (mio === peticion) {
    EV.cargando = false;
    $('#ev-galeria').style.opacity = '';
  }
  return true;
}

function chipsDe(cont, valores) {
  const c = $(cont); c.innerHTML = '';
  valores.forEach((v) => {
    const chip = el('div', 'chip', String(v.etiqueta ?? v));
    chip.dataset.v = v.valor ?? v;
    chip.onclick = () => { chip.classList.toggle('on'); pedirEventos(); };
    c.appendChild(chip);
  });
}

['#fl-desde', '#fl-hasta', '#fl-durmin', '#fl-durmax'].forEach((s) => {
  $(s).addEventListener('change', pedirEventos);
  $(s).addEventListener('input', pedirEventos);
});
['#fl-video', '#fl-huecos', '#fl-orden'].forEach(
  (s) => $(s).addEventListener('change', pedirEventos));
$('#fl-marcados').addEventListener('change', pedirEventos);

$('#fl-limpiar').onclick = () => {
  ['#fl-desde', '#fl-hasta', '#fl-durmin', '#fl-durmax'].forEach((s) => { $(s).value = ''; });
  ['#fl-video', '#fl-huecos'].forEach((s) => { $(s).value = ''; });
  $('#fl-orden').value = 'desc';
  $('#fl-marcados').checked = false;
  document.querySelectorAll('.chip.on').forEach((c) => c.classList.remove('on'));
  pedirEventos();
};

$('#fl-vista').onclick = () => {
  EV.vista = EV.vista === 'galeria' ? 'tabla' : 'galeria';
  $('#fl-vista').textContent = EV.vista === 'galeria' ? 'Ver como tabla' : 'Ver como galería';
  try { localStorage.setItem('fv_vista', EV.vista); } catch (_) {}
  pintarEventos();
};

// Un evento marcado desde el visor debe verse marcado también en la lista.
document.addEventListener('fv:marcado', (e) => {
  const it = EV.items.find((x) => x.event_id === e.detail.event_id);
  if (it) { it.starred = e.detail.starred; pintarEventos(); }
});

// Enlace directo: /#evento=<id> abre ese clip al entrar.
async function abrirDesdeURL() {
  const m = location.hash.match(/evento=([^&]+)/);
  if (!m) return;
  try {
    const ev = await api(`/api/events/${encodeURIComponent(decodeURIComponent(m[1]))}`);
    document.querySelector('nav button[data-tab="eventos"]').click();
    window.FVViewer.abrir(ev, { lista: [ev] });
  } catch (_) {}
}

// -- explorador del share --------------------------------------------------
async function explorar(path) {
  let r;
  try { r = await api(`/api/browse?path=${encodeURIComponent(path)}`); }
  catch (e) { $('#share-ruta').textContent = `no se pudo leer: ${e.message}`; return; }

  const nav = $('#share-ruta'); nav.innerHTML = '';
  const raiz = el('span', 'crumb', '(raíz)'); raiz.onclick = () => explorar('');
  nav.appendChild(raiz);
  let acc = '';
  (r.path ? r.path.split('/') : []).forEach((p) => {
    acc = acc ? `${acc}/${p}` : p;
    const aqui = acc;
    nav.appendChild(el('span', '', ' / '));
    const c = el('span', 'crumb', p); c.onclick = () => explorar(aqui);
    nav.appendChild(c);
  });

  const filas = r.dirs.map((d) => ({ tipo: '📁', nombre: d, size: null, dir: true }))
    .concat(r.files.map((f) => ({ tipo: '📄', nombre: f.name, size: f.size, dir: false })));
  const tb = $('#share-tabla');
  tabla(tb, [
    { t: '', v: (f) => f.tipo },
    { t: 'nombre', v: (f) => f.nombre },
    { t: 'tamaño', n: 1, v: (f) => f.dir ? '' : bytes(f.size) },
  ], filas);
  Array.from(tb.tBodies[0].rows).forEach((tr, i) => {
    const f = filas[i];
    if (f && f.dir) {
      tr.style.cursor = 'pointer';
      tr.onclick = () => explorar(r.path ? `${r.path}/${f.nombre}` : f.nombre);
    }
  });
  if (r.truncated) $('#share-tabla').insertAdjacentHTML('afterend',
    '<p class="note">listado recortado a 200 ficheros</p>');
}

// -- arranque --------------------------------------------------------------
(async function () {
  await cargarConfig().catch(() => {});
  avisoRetencion();
  try {
    const c = await api('/api/cameras');
    CAMARAS = c.cameras;
    chipsDe('#fl-camaras', CAMARAS);
    chipsDe('#fl-etiquetas', ['person', 'dog', 'cat', 'car']);
    chipsDe('#fl-horas', Array.from({ length: 24 },
      (_, h) => ({ valor: h, etiqueta: String(h).padStart(2, '0') })));
  } catch (_) {}
  try {
    const v = localStorage.getItem('fv_vista');
    if (v) { EV.vista = v; $('#fl-vista').textContent =
      v === 'galeria' ? 'Ver como tabla' : 'Ver como galería'; }
  } catch (_) {}
  abrirDesdeURL();
  pintarChips();
  cargarEstado();
  simular();
  setInterval(cargarEstado, 5000);
})();
