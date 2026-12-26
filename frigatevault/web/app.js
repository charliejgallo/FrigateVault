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
    throw new Error(T('sesión caducada'));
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
  if (inalcanzable) return T('nunca a este ritmo');
  if (d === null || d === undefined) return '—';
  if (!isFinite(d)) return T('nunca a este ritmo');
  if (d > 730) return T('{0} años', (d / 365).toFixed(1));
  if (d < 1) return T('menos de un día');
  return T('{0} días', Math.round(d));
}
const fecha = (t) => t ? new Date(t * 1000).toLocaleString() : '—';
function tabla(tb, cols, filas) {
  tb.innerHTML = '';
  const thead = tb.createTHead().insertRow();
  cols.forEach((c) => { const th = el('th', c.n ? 'n' : '', c.t); thead.appendChild(th); });
  const body = tb.createTBody();
  if (!filas.length) {
    const td = body.insertRow().insertCell();
    td.colSpan = cols.length; td.className = 'note'; td.textContent = T('sin datos todavía');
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
  catch (e) { $('#salud').innerHTML = '<span class="dot bad"></span>'; $('#salud').append(T('sin servicio: {0}', e.message)); return; }

  const m = s.mqtt, c = s.counters;
  const desde = m.last_message_at ? Math.round(Date.now() / 1000 - m.last_message_at) : null;
  // El silencio no es un síntoma: el ritmo de eventos varía muchísimo según la
  // hora. La salud la dice la conexión, no que lleguen mensajes.
  const h = s.health;
  const punto = { ok: 'ok', advertencia: 'warn', problema: 'bad' }[h.state] || 'warn';
  $('#salud').innerHTML = `<span class="dot ${punto}"></span><b id="salud-motivo"></b> · ` +
    (m.connected ? T('MQTT conectado') : T('MQTT caído')) + ' · ' +
    (desde !== null ? T('último mensaje hace {0}s', desde) : T('aún sin mensajes')) +
    (s.dry_run ? ` · <b>${T('SIMULACIÓN')}</b>` : '');

  $('#salud-motivo').textContent = h.state === 'ok' ? T('Todo en orden')
    : h.state === 'arrancando' ? T('Arrancando')
      : `${T(h.state === 'problema' ? 'Problema' : 'Advertencia')}: ${h.reason}`;

  // Los motivos vienen calculados al momento; de los avisos solo se añade lo que
  // no es una avería, porque esos se refrescan cada medio minuto.
  pintarAvisos(h.issues.map((i) => ({ ...i,
    severity: i.level === 'problema' ? 'grave' : 'aviso' }))
    .concat((s.alerts || []).filter((a) => a.key === 'purga_cerca')));
  pintarFallidos(s.failures);
  $('#disco-card').hidden = !s.nas.wrong_disk;
  pintarRecuperacion(s.recovery);
  pintarVersion(s.update);

  const g = $('#estado'); g.innerHTML = '';
  g.appendChild(stat(T('eventos procesados'), c.processed,
    T('{0} sin vídeo · {1} con error', c.skipped, c.errors)));
  g.appendChild(stat(T('archivado (sesión)'), bytes(c.archived_bytes)));
  g.appendChild(stat(T('en el archivo'), T('{0} ficheros', s.totals.files), bytes(s.totals.bytes)));
  g.appendChild(stat(T('cola'), s.queue, T('{0} trabajadores', s.workers)));
  g.appendChild(stat(T('por evento'), `${c.median_seconds}s`, T('mediana')));
  g.appendChild(stat(T('huecos'), c.gaps,
    c.gaps ? T('{0}s en total que Frigate ya no tenía', (c.gap_seconds || 0).toFixed(0))
           : T('grabación completa')));

  // -- series por hora
  try {
    const se = await api('/api/metrics/series?hours=24');
    const p = se.points;
    const evs = p.map((x) => ({ t: x.t, v: x.events }));
    const bys = p.map((x) => ({ t: x.t, v: x.bytes }));
    const totalEv = evs.reduce((a, x) => a + x.v, 0);
    const totalBy = bys.reduce((a, x) => a + x.v, 0);

    $('#ev-h-valor').innerHTML = `${totalEv}<span class="unit">${T('en 24 h')}</span>`;
    // Cuando el servicio lleva poco tiempo, casi todo el gráfico son horas
    // anteriores a su arranque. Decirlo evita leerlas como "no pasó nada".
    const conDatos = p.filter((x) => x.events > 0 || x.bytes > 0).length;
    const aviso = conDatos < 4 ? ' · ' + T('solo {0} h con datos', conDatos) : '';
    $('#ev-h-sub').textContent = T('pico {0}/h', Math.max(...evs.map((x) => x.v), 0)) + aviso;
    $('#ev-h-chart').replaceChildren(C.barras(evs, { color: 'var(--accent)' }));

    $('#by-h-valor').innerHTML = `${bytes(totalBy)}<span class="unit">${T('en 24 h')}</span>`;
    $('#by-h-sub').textContent = T('{0}/h de media', bytes(totalBy / 24));
    $('#by-h-chart').replaceChildren(C.barras(bys, {
      color: '#22c55e', formato: bytes,
    }));
  } catch (_) {}

  // -- ocupación y reparto
  const f = await api('/api/forecast').catch(() => null);
  if (f) {
    $('#ocupacion').replaceChildren(C.ocupacion(f.used_bytes, f.quota_bytes, { formato: bytes }));
    const v = el('div', 'verdict' + (f.binding === 'espacio' ? ' warn' : ''));
    const porTiempo = f.days_until_age_unreachable ? T('nunca a este ritmo')
      : T('en {0}', dias(f.days_until_age));
    const porEspacio = f.days_until_quota_unreachable ? T('nunca a este ritmo')
      : T('en {0}', dias(f.days_until_quota));
    v.innerHTML = T('Manda el <b>{0}</b>: la purga empezará en <b>{1}</b>. Por tiempo vencería {2}; por espacio, {3}.', T(f.binding), dias(f.days, f.days_unreachable), porTiempo, porEspacio);
    v.style.marginTop = '14px';
    $('#ocupacion').appendChild(v);
    $('#ocup-sub').textContent = s.disk
      ? T('disco: {0} libres de {1}', bytes(s.disk.free), bytes(s.disk.total)) : '';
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
      { t: T('cámara'), v: (r) => r.camera },
      { t: T('eventos'), n: 1, v: (r) => r.events },
      { t: T('con vídeo'), n: 1, v: (r) => r.with_video },
      { t: T('ocupa'), n: 1, v: (r) => bytes(r.bytes) },
      { t: T('% del total'), n: 1, v: (r) => `${(r.share * 100).toFixed(1)} %` },
      { t: T('ritmo'), n: 1, v: (r) => T('{0}/h', bytes(r.bytes_per_hour)) },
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
  const d = s.cloud || {};
  const dr = $('#dbx-resumen'); dr.innerHTML = '';
  if (!d.configured) {
    dr.appendChild(el('p', 'note', T('Sin autorizar. La copia fuera de casa está desactivada.')));
  } else {
    const gg = el('div', 'grid');
    gg.appendChild(stat(T('subido'), T('{0} ficheros', d.files), bytes(d.bytes)));
    gg.appendChild(stat(T('en cola'), d.pending, d.stuck ? T('{0} atascados', d.stuck) : T('al día')));
    gg.appendChild(stat(T('retención'), T('{0} días', d.retention_days), d.remote_root));
    if (d.workers) gg.appendChild(stat(T('subidas a la vez'), d.workers,
      d.workers < d.max_workers
        ? T('bajado de {0}: Dropbox pidió calma', d.max_workers)
        : T('al máximo configurado')));
    dr.appendChild(gg);
    if (d.space) {
      dr.appendChild(el('p', 'note', T('Espacio en Dropbox')));
      dr.appendChild(C.ocupacion(d.space.used, d.space.allocated, { formato: bytes }));
    }
    if (d.needs_authorization) {
      dr.appendChild(el('div', 'verdict bad', d.last_error || T('hay que reautorizar')));
    }
  }

  // -- salud
  const sd = $('#salud-detalle'); sd.innerHTML = '';
  const filas = [
    ['MQTT', m.connected ? T('conectado') : T('CAÍDO'), T('{0} mensajes · {1} eventos cerrados', m.messages, m.events)],
    [T('Cola de archivado'), T('{0} en espera', s.queue), T('{0} trabajadores', s.workers)],
    [T('Aplazados por cola llena'), c.dropped, c.dropped ? T('el archivado no da abasto') : ''],
    [T('Carpeta de Frigate'), s.share.ok ? T('responde') : T('NO RESPONDE'), s.share.error || ''],
    [T('Escritura en el NAS'), s.nas.ok ? T('bien') : T('FALLA'), s.nas.error || ''],
    [T('Vídeos sin sincronizar'), s.failures.total,
      s.failures.reviewed ? T('{0} revisados', s.failures.reviewed) : ''],
    [T('Errores'), c.errors, (c.last_error || '').slice(0, 80)],
    [T('En marcha desde hace'), dias(s.uptime / 86400), ''],
    [T('Versión'), s.update.current, s.update.available ? T('hay una nueva: {0}', s.update.latest)
      : s.update.checked_at ? T('al día, comprobado el {0}', fecha(s.update.checked_at)) : ''],
  ];
  if (s.last_purge && s.last_purge.at) {
    filas.push([T('Última purga'), T('{0} borrados', s.last_purge.deleted),
      `${bytes(s.last_purge.bytes_freed || 0)} · ${fecha(s.last_purge.at)}`]);
  }
  const t = document.createElement('table');
  tabla(t, [
    { t: T('qué'), v: (r) => r[0] },
    { t: T('estado'), v: (r) => String(r[1]) },
    { t: T('detalle'), v: (r) => r[2] },
  ], filas);
  sd.appendChild(t);
  $('#salud-sub').textContent = c.errors ? T('{0} errores', c.errors) : T('sin errores');

  const met = await api('/api/metrics?days=7').catch(() => null);
  if (met) {
    tabla($('#motivos'), [
      { t: T('motivo'), v: (r) => T(r.reason || '—') },
      { t: T('eventos'), n: 1, v: (r) => r.n },
    ], met.skip_reasons);
  }
}

// -- disco y recuperación --------------------------------------------------
$('#disco-aceptar').onclick = async () => {
  if (!confirm(T('FrigateVault empezará a archivar en el disco que hay ahora. Hazlo solo si lo cambiaste a propósito. ¿Continuar?'))) return;
  try {
    const r = await post('/api/disk/accept');
    $('#disco-estado').textContent = r.error;
  } catch (e) { $('#disco-estado').textContent = e.message; }
  cargarEstado();
};

let recPlan = null;

function pintarRecuperacion(r) {
  const op = $('#rec-periodo option[value=parada]');
  if (r.gap && op.hidden) $('#rec-periodo').value = 'parada';
  if (!r.gap && !op.hidden && $('#rec-periodo').value === 'parada') $('#rec-periodo').value = '3';
  op.hidden = !r.gap;
  $('#rec-sub').textContent = r.pending
    ? T('recuperando: faltan {0} de {1}', r.pending, Math.max(r.pending, r.last ? r.last.events : 0))
    : r.gap ? T('no se escuchó a Frigate del {0} al {1}', fecha(r.gap.from), fecha(r.gap.to)) : '';
}

function olvidarPlan() {
  recPlan = null;
  $('#rec-traer').hidden = true;
  $('#rec-tabla').innerHTML = '';
  $('#rec-estado').textContent = '';
}
$('#rec-periodo').onchange = olvidarPlan;

$('#rec-mirar').onclick = async () => {
  const p = $('#rec-periodo').value, b = $('#rec-mirar'), nota = $('#rec-estado');
  olvidarPlan();
  b.disabled = true;
  nota.textContent = T('comparando con Frigate…');
  try {
    const r = await post('/api/recover/scan', p === 'parada' ? { since_gap: true } : { days: Number(p) });
    if (!r.missing) {
      nota.textContent = T('no falta nada: los {0} eventos de Frigate están registrados', r.found);
      return;
    }
    recPlan = r;
    nota.textContent = T('faltan {0} de {1} eventos · {2} con vídeo · unos {3}', r.missing, r.found, r.with_video, bytes(r.bytes));
    $('#rec-traer').hidden = false;
    tabla($('#rec-tabla'), [
      { t: T('cámara'), v: (c) => c.camera },
      { t: T('eventos'), n: 1, v: (c) => c.events },
      { t: T('con vídeo'), n: 1, v: (c) => c.with_video },
      { t: T('ocupa'), n: 1, v: (c) => bytes(c.bytes) },
    ], r.by_camera);
  } catch (e) { nota.textContent = e.message; } finally { b.disabled = false; }
};

$('#rec-traer').onclick = async () => {
  if (!recPlan) return;
  const id = recPlan.id;
  olvidarPlan();
  try {
    const r = await post('/api/recover', { id });
    $('#rec-estado').textContent = T('{0} eventos en camino; lo que Frigate ya haya borrado quedará sin vídeo', r.queued);
  } catch (e) { $('#rec-estado').textContent = e.message; }
  cargarEstado();
};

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
  if (!CAMARAS.length) c.appendChild(el('span', 'note', T('aún no se ha visto ninguna cámara')));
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
  $('#veredicto').textContent = T('calculando…');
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
      if (mio === simN) $('#veredicto').textContent = T('no se pudo simular: {0}', e.message);
      return;
    }
    // Si mientras venía esta respuesta se tocó otro filtro, la que llega tarde
    // se descarta: pintarla mostraría un número que ya no corresponde.
    if (mio !== simN) return;

    const inalcanzable = r.days_until_quota_unreachable;
    const dur = r.days_until_quota;
    const v = $('#veredicto');
    v.className = 'verdict' + (inalcanzable ? '' : dur < 30 ? ' bad' : dur < 90 ? ' warn' : '');
    v.innerHTML = T('<b>{0}/día</b> · <b>{1}</b> vídeos al día de {2} eventos · el tope dura <b>{3}</b>', bytes(r.total_bytes_per_day), Math.round(r.selected_per_day), Math.round(r.events_per_day), dias(dur, inalcanzable));

    const g = $('#sim-cifras'); g.innerHTML = '';
    g.appendChild(stat(T('vídeo'), T('{0}/día', bytes(r.video_bytes_per_day))));
    g.appendChild(stat(T('imágenes'), T('{0}/día', bytes(r.snapshot_bytes_per_day))));
    g.appendChild(stat(T('retención alcanzable'), dias(dur, inalcanzable),
      (!inalcanzable && dur < r.retention_days)
        ? T('no llegarás a los {0} días configurados', r.retention_days) : ''));
    g.appendChild(stat(T('muestra'), T('{0} eventos', r.sample_events),
      T('{0} h observadas', (r.days_observed * 24).toFixed(1)) +
      (r.measured ? '' : ' · ' + T('tamaños estimados, aún sin medir'))));

    const filas = Object.entries(r.by_camera).map(([k, x]) => ({ cam: k, ...x }));
    filas.sort((a, b) => b.video_bytes - a.video_bytes);
    tabla($('#sim-tabla'), [
      { t: T('cámara'), v: (f) => f.cam },
      { t: T('eventos/día'), n: 1, v: (f) => Math.round(f.events_per_day || 0) },
      { t: T('con vídeo'), n: 1, v: (f) => Math.round(f.selected_per_day || 0) },
      { t: T('vídeo/día'), n: 1, v: (f) => bytes(f.video_bytes) },
      { t: T('imágenes/día'), n: 1, v: (f) => bytes(f.snapshot_bytes) },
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
    alert(T('Filtros aplicados. Afectan a los eventos que lleguen a partir de ahora.'));
  } catch (e) { alert(T('No se pudo aplicar: {0}', e.message)); }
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
  $('#cfg-idioma').replaceChildren(...Object.entries(c.languages).map(([k, v]) => {
    const o = el('option', '', v); o.value = k; o.selected = k === c.language; return o;
  }));
  if (!$('#sim-tope').value) $('#sim-tope').value = Math.round(c.max_bytes_nas / GIB);
  $('#sim-snap').value = c.keep_clean_copies ? 'both' : c.keep_snapshots ? 'jpg' : 'none';
  (c.filter.exclude_cameras || []).forEach((cam) => { estadoCam[cam] = false; });

  $('#con-smb-user').value = c.smb_user;
  $('#con-mqtt-user').value = c.mqtt_user;
  $('#pw-actual-l').hidden = !c.password_set;

  tabla($('#cfg-conn'), [
    { t: T('qué'), v: (r) => r.k }, { t: T('valor'), v: (r) => r.v },
  ], [
    { k: T('servidor SMB'), v: `${c.smb_host} / ${c.smb_share}` },
    { k: T('raíz de Frigate'), v: c.frigate_root },
    { k: T('broker MQTT'), v: `${c.mqtt_host} · ${c.mqtt_topic}` },
    { k: T('archivo'), v: c.archive_dir },
  ]);
}

function avisoRetencion() {
  const nas = Number($('#cfg-nas').value), dbx = Number($('#cfg-dbx').value);
  const malo = dbx >= nas;
  $('#cfg-aviso').style.color = malo ? 'var(--bad)' : '';
  $('#cfg-aviso').textContent = malo
    ? T('Dropbox ({0} d) debe retener MENOS que el NAS ({1} d).', dbx, nas)
    : T('Dropbox debe retener siempre menos que el NAS. Con esa regla el NAS nunca puede purgar algo que solo estuviera en la nube.');
  $('#cfg-guardar').disabled = $('#cfg-guardar2').disabled = malo;
}
['#cfg-nas', '#cfg-dbx'].forEach((s) => $(s).addEventListener('input', avisoRetencion));

$('#cfg-idioma').onchange = async () => {
  try {
    // Con lo que hay guardado y no con el formulario: puede tener cambios a medias.
    const c = await api('/api/config');
    await put('/api/config', { ...c, language: $('#cfg-idioma').value });
    location.reload();
  } catch (e) { $('#cfg-idioma-estado').textContent = T('error: {0}', e.message); }
};

async function guardarConfig(donde) {
  donde.textContent = T('guardando…');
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
    donde.textContent = T('guardado');
    await cargarConfig(); cargarEstado();
  } catch (e) { donde.textContent = T('error: {0}', e.message); }
}
$('#cfg-guardar').onclick = () => guardarConfig($('#cfg-estado'));
$('#cfg-guardar2').onclick = () => guardarConfig($('#cfg-estado2'));

for (const que of ['smb', 'mqtt']) {
  $(`#con-${que}-ok`).onclick = async (ev) => {
    const boton = ev.currentTarget, estado = $(`#con-${que}-estado`), clave = $(`#con-${que}-pass`);
    boton.disabled = true;
    estado.textContent = T('probando…');
    try {
      await put('/api/connection', { which: que,
        username: $(`#con-${que}-user`).value, password: clave.value });
      clave.value = '';
      estado.textContent = T('funciona; guardado');
      cargarEstado();
    } catch (e) { estado.textContent = T('error: {0}', e.message); }
    boton.disabled = false;
  };
}

$('#pw-ok').onclick = async () => {
  const [actual, nueva, repite] = ['#pw-actual', '#pw-nueva', '#pw-repite'].map((s) => $(s));
  const estado = $('#pw-estado');
  if (!nueva.value) { estado.textContent = T('escribe la contraseña nueva'); return; }
  if (nueva.value !== repite.value) { estado.textContent = T('las dos no coinciden'); return; }
  const primera = $('#pw-actual-l').hidden;
  try {
    await post('/api/password', { current: actual.value, new: nueva.value });
    if (primera) { location.reload(); return; }      // antes no había sesión: toca entrar
    actual.value = nueva.value = repite.value = '';
    estado.textContent = T('contraseña cambiada');
  } catch (e) { estado.textContent = T('error: {0}', e.message); }
};

// -- purga -----------------------------------------------------------------
let planActual = null;

async function cargarPurga() {
  $('#purga-resumen').textContent = T('calculando…');
  try {
    const p = await post('/api/purge', { apply: false });
    planActual = p;
    const d = $('#purga-resumen'); d.innerHTML = '';
    if (!p.planned && !p.missing) {
      d.appendChild(el('div', '', T('No hay nada que purgar.')));
      $('#purga-apply').disabled = true;
    } else {
      const motivos = Object.entries(p.by_reason).map(([k, v]) => T('{0} por {1}', v, T(k))).join(', ');
      d.appendChild(el('div', 'verdict warn',
        T('Se borrarían {0} ficheros ({1}) y se liberarían {2}.', p.planned, motivos, bytes(p.bytes))));
      $('#purga-apply').disabled = p.planned === 0;
    }
    if (p.unsafe) d.appendChild(el('p', 'note',
      T('{0} ruta(s) registradas caen fuera del archivo; no se tocan.', p.unsafe)));
    if (p.missing) d.appendChild(el('p', 'note',
      T('{0} fichero(s) ya no estaban en disco; se cerrará su registro.', p.missing)));
    d.appendChild(el('p', 'note', T('Corte: anterior a {0}.', fecha(p.cutoff))));

    tabla($('#purga-tabla'), [
      { t: T('motivo'), v: (r) => T(r.reason) },
      { t: T('fecha del suceso'), v: (r) => fecha(r.event_time) },
      { t: T('tamaño'), n: 1, v: (r) => bytes(r.size) },
      { t: T('ruta'), v: (r) => r.path },
    ], p.sample || []);
  } catch (e) { $('#purga-resumen').textContent = T('error: {0}', e.message); }

  try {
    const r = await api('/api/reconcile');
    const d = $('#reconcile'); d.innerHTML = '';
    d.appendChild(el('div', '',
      T('{0} ficheros en disco ({1}) · {2} registrados ({3})', r.on_disk, bytes(r.disk_bytes), r.registered, bytes(r.registered_bytes))));
    if (r.orphans.length) d.appendChild(el('p', 'note',
      T('{0} huérfano(s), {1}: ocupan espacio que el purgador no puede reclamar, porque solo borra lo que tiene registrado.', r.orphans.length, bytes(r.orphan_bytes))));
    if (r.ghosts.length) d.appendChild(el('p', 'note',
      T('{0} registro(s) sin fichero en disco.', r.ghosts.length)));
    if (!r.orphans.length && !r.ghosts.length)
      d.appendChild(el('p', 'note', T('El disco y el registro coinciden.')));
  } catch (e) { $('#reconcile').textContent = T('error: {0}', e.message); }
}

$('#purga-sim').onclick = cargarPurga;
$('#purga-apply').onclick = async () => {
  if (!planActual) return;
  // Bajar una retención puede volver purgables miles de ficheros de golpe: se
  // confirma con las cifras delante.
  if (!confirm(T('Se borrarán {0} ficheros y se liberarán {1}.', planActual.planned, bytes(planActual.bytes)) + '\n\n'
    + T('Esto no se puede deshacer. ¿Continuar?'))) return;
  try {
    const r = await post('/api/purge', { apply: true });
    alert(T('Borrados {0} de {1} planeados. Liberado {2}.', r.deleted, r.planned, bytes(r.bytes_freed)));
    cargarPurga(); cargarEstado();
  } catch (e) { alert(T('Error: {0}', e.message)); }
};

// -- versión nueva ----------------------------------------------------------
function pintarVersion(u) {
  $('#version-card').hidden = !u.available;
  if (!u.available) return;
  $('#version-sub').textContent = T('{0}, y tienes la {1}', u.latest, u.current);
  $('#version-notas').textContent = u.notes;
  $('#version-enlace').href = u.url;
}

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
  e.textContent = T('un momento…');
  try {
    const r = await post(ruta, cuerpo);
    e.textContent = hecho(r);
  } catch (err) { e.textContent = T('error: {0}', err.message); }
  fallidosOcupado = false;
  cargarEstado();
}
const reintentados = (r) => T('{0} de vuelta en la cola', r.requeued);
const revisados = (r) => T('{0} actualizado(s)', r.changed);

async function pintarFallidos(f) {
  $('#fallidos-card').hidden = !f.total;
  if (!f.total || fallidosOcupado) return;
  $('#fallidos-sub').textContent = f.reviewed
    ? T('{0} sin revisar · {1} revisados', f.unreviewed, f.reviewed) : `${f.total}`;
  $('#fallidos-revisar').disabled = !f.unreviewed;
  $('#fallidos-quitar').hidden = !f.reviewed;

  let d;
  try { d = await api('/api/failures'); } catch (_) { return; }
  if (fallidosOcupado) return;
  const tb = $('#fallidos'); tb.innerHTML = '';
  const cab = tb.createTHead().insertRow();
  [T('vídeo'), T('cámara'), T('fecha'), T('destino'), T('intentos'), T('último error'), T('estado'), '']
    .forEach((t) => cab.appendChild(el('th', t === T('intentos') ? 'n' : '', t)));
  const cuerpo = tb.createTBody();
  d.items.forEach((x) => {
    const tr = cuerpo.insertRow();
    if (x.reviewed_at) tr.style.opacity = '.6';
    const celda = (t, cls) => { const td = tr.insertCell();
      if (cls) td.className = cls; td.textContent = t; return td; };
    celda(x.name ? x.name.split('/').pop() : x.event_id, 'mono').title = x.name || x.event_id;
    celda(x.camera || '—');
    celda(fecha(x.event_time));
    celda(x.dest_title);
    celda(x.attempts, 'n');
    const err = celda(x.reviewed_at && x.error ? '' : x.error || '—');
    err.style.minWidth = '220px';
    if (x.reviewed_at && x.error) {      // ya se vio: que no ocupe media pantalla
      const det = el('details');
      det.append(el('summary', '', T('ver detalle')), el('div', '', x.error));
      err.appendChild(det);
    }
    celda(x.retry_at ? T('reintentando') : x.reviewed_at ? T('revisado') : T('sin revisar'));
    const b = el('div', 'row'); tr.insertCell().appendChild(b);
    const re = el('button', 'ghost', T('Reintentar'));
    re.disabled = !!x.retry_at;
    re.onclick = () => accionFallidos('/api/failures/retry', { ids: [x.id] }, reintentados);
    const rv = el('button', 'ghost', x.reviewed_at ? T('Volver a sin revisar') : T('Revisado'));
    rv.onclick = () => accionFallidos('/api/failures/review',
      { ids: [x.id], reviewed: !x.reviewed_at }, revisados);
    b.append(re, rv);
    if (x.reviewed_at) {
      const q = el('button', 'ghost', T('Quitar de la lista'));
      q.onclick = () => quitarFallidos([x.id]);
      b.append(q);
    }
  });
}
$('#fallidos-reintentar').onclick = () =>
  accionFallidos('/api/failures/retry', {}, reintentados);
const quitarFallidos = (ids) => {
  if (confirm(T('Dejarán de mostrarse y de contar, pero siguen sin sincronizar. ¿Quitar de la lista?')))
    accionFallidos('/api/failures/dismiss', { ids }, revisados);
};
$('#fallidos-quitar').onclick = () => quitarFallidos(null);
$('#fallidos-revisar').onclick = () =>
  accionFallidos('/api/failures/review', { reviewed: true }, revisados);

async function cargarInforme() {
  const C = window.FVCharts;
  const dias = Number($('#inf-dias').value);
  let r;
  try { r = await api(`/api/report?days=${dias}`); }
  catch (e) { $('#inf-veredicto').textContent = T('error: {0}', e.message); return; }

  $('#inf-veredicto').textContent = r.verdict;
  $('#inf-sub').textContent = r.observed_days < r.days * 0.8
    ? T('solo {0} días observados', r.observed_days.toFixed(1)) : '';

  const g = $('#inf-cifras'); g.innerHTML = '';
  g.appendChild(stat(T('eventos vistos'), r.events, T('{0} con vídeo', r.with_video)));
  g.appendChild(stat(T('archivado'), bytes(r.bytes), T('{0} ficheros · {1} vídeos', r.files, r.videos)));
  g.appendChild(stat(T('ritmo'), T('{0}/día', bytes(r.bytes_per_day))));
  g.appendChild(stat(T('a Dropbox'), bytes(r.to_dropbox.bytes), T('{0} ficheros', r.to_dropbox.files)));
  if (r.purged.files) g.appendChild(stat(T('purgado'), bytes(r.purged.bytes),
    T('{0} ficheros', r.purged.files)));
  if (r.with_gaps) g.appendChild(stat(T('con huecos'), r.with_gaps,
    T('vídeos a los que les faltaba grabación')));

  const pts = r.by_day.map((d) => ({ t: Date.parse(d.dia) / 1000, v: d.bytes }));
  $('#inf-chart').replaceChildren(C.barras(pts, { color: '#22c55e', formato: bytes, alto: 110 }));

  tabla($('#inf-camaras'), [
    { t: T('cámara'), v: (x) => x.camera },
    { t: T('eventos'), n: 1, v: (x) => x.eventos },
    { t: T('ocupa'), n: 1, v: (x) => bytes(x.bytes) },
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
      { t: T('cuándo'), v: (a) => fecha(a.at) },
      { t: T('estado'), v: (a) => a.active ? T('activo') : T('resuelto') },
      { t: T('aviso'), v: (a) => a.title },
      { t: T('detalle'), v: (a) => a.detail },
    ], al.history.slice().reverse());
  } catch (_) {}
}

$('#inf-dias').onchange = cargarInforme;
$('#inf-copiar').onclick = async () => {
  const dias = Number($('#inf-dias').value);
  const t = await fetch(`/api/report?days=${dias}&fmt=text`).then((r) => r.text());
  try {
    await navigator.clipboard.writeText(t);
    $('#inf-sub').textContent = T('copiado al portapapeles');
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
  catch (e) { $('#dbx-estado').textContent = T('error: {0}', e.message); return; }

  const g = $('#dbx-estado'); g.innerHTML = '';
  g.appendChild(stat(T('estado'), d.configured ? T('autorizado') : T('sin autorizar'),
    d.account || ''));
  g.appendChild(stat(T('en la cola'), d.pending, d.stuck ? T('{0} atascados', d.stuck) : ''));
  g.appendChild(stat(T('subido'), T('{0} ficheros', d.files), bytes(d.bytes)));
  g.appendChild(stat(T('retención'), T('{0} días', d.retention_days), d.remote_root));
  if (d.space) {
    const pct = d.space.allocated ? 100 * d.space.used / d.space.allocated : 0;
    g.appendChild(stat(T('espacio en Dropbox'), bytes(d.space.used),
      T('de {0} ({1} %)', bytes(d.space.allocated), pct.toFixed(1))));
  }
  if (d.last_upload && d.last_upload.at) {
    g.appendChild(stat(T('última tanda'), T('{0} subidos', d.last_upload.uploaded),
      `${bytes(d.last_upload.bytes)} · ${fecha(d.last_upload.at)}`));
  }

  const av = $('#dbx-aviso'); av.innerHTML = '';
  if (d.paused_until > Date.now() / 1000) {
    av.appendChild(el('div', 'verdict warn',
      T('Dropbox pidió esperar; se reanuda {0}.', fecha(d.paused_until))));
  }
  if (d.needs_authorization) {
    const v = el('div', 'verdict bad');
    v.append(el('b', '', T('Hay que arreglar los permisos de la app.')), ` ${d.last_error || ''} `,
      T('Nada se ha marcado como fallido: la cola espera intacta.'));
    av.appendChild(v);
  }
  if (d.stuck) {
    av.appendChild(el('p', 'note',
      T('{0} fichero(s) agotaron sus reintentos y salieron de la cola para no bloquear a los de detrás. Están en Resumen, con su motivo; también puedes devolverlos con «Reintentar los atascados».', d.stuck)));
  }
  const t = d.trend || {};
  if (t.known) {
    const p = el('p', 'note');
    if (t.draining === true) {
      const h = Math.round(t.minutes_to_empty / 60);
      p.textContent = h >= 2
        ? T('Subiendo {0}/min: la cola se vacía en unas {1} horas.', t.uploads_per_min, h)
        : T('Subiendo {0}/min: la cola se vacía en {1} minutos.', t.uploads_per_min, t.minutes_to_empty);
    } else if (t.draining === false) {
      const v = el('div', 'verdict bad');
      v.append(el('b', '', T('La cola crece.')), ` ${t.warning || ''} `,
        T('Entran {0} ficheros/min más de los que salen: aprieta los filtros o sube menos cámaras a Dropbox.', Math.abs(t.queue_change_per_min)));
      av.appendChild(v);
    } else {
      p.textContent = T('Subiendo {0}/min: la cola se mantiene estable.', t.uploads_per_min);
    }
    if (p.textContent) av.appendChild(p);
  }
  if (d.last_error) av.appendChild(el('p', 'note', T('Último error: {0}', d.last_error)));

  $('#dbx-auth').style.display = d.configured ? 'none' : '';
  $('#dbx-gestion').style.display = d.configured ? '' : 'none';
}

$('#dbx-url').onclick = async () => {
  const key = $('#dbx-key').value.trim();
  if (!key) { $('#dbx-auth-estado').textContent = T('Falta la App key.'); return; }
  try {
    const r = await post('/api/dropbox/auth-url', { app_key: key });
    $('#dbx-enlace').href = r.url;
    $('#dbx-paso2').style.display = '';
    $('#dbx-auth-estado').textContent = '';
  } catch (e) { $('#dbx-auth-estado').textContent = T('error: {0}', e.message); }
};

$('#dbx-confirmar').onclick = async () => {
  $('#dbx-auth-estado').textContent = T('confirmando…');
  try {
    await post('/api/dropbox/authorize', {
      app_key: $('#dbx-key').value.trim(), code: $('#dbx-code').value.trim(),
    });
    $('#dbx-auth-estado').textContent = T('autorizado');
    $('#dbx-code').value = '';
    cargarDropbox();
  } catch (e) { $('#dbx-auth-estado').textContent = T('error: {0}', e.message); }
};

$('#dbx-olvidar').onclick = async () => {
  if (!confirm(T('Se olvidará la autorización. Lo ya subido a Dropbox no se toca.'))) return;
  await post('/api/dropbox/forget');
  cargarDropbox();
};

$('#dbx-subir').onclick = async () => {
  $('#dbx-accion').textContent = T('subiendo…');
  try {
    const r = await post('/api/dropbox/upload-now');
    $('#dbx-accion').textContent =
      T('subidos {0} ({1}), {2} omitidos, {3} con error', r.uploaded, bytes(r.bytes), r.skipped, r.failed)
      + (r.errors.length ? ` — ${r.errors[0]}` : '');
    cargarDropbox();
  } catch (e) { $('#dbx-accion').textContent = T('error: {0}', e.message); }
};

$('#dbx-reintentar').onclick = async () => {
  const r = await post('/api/dropbox/retry');
  $('#dbx-accion').textContent = T('{0} fichero(s) devueltos a la cola', r.requeued);
  cargarDropbox();
};

$('#dbx-purgar').onclick = async () => {
  const r = await post('/api/dropbox/purge', { apply: false });
  $('#dbx-accion').textContent = r.deleted
    ? T('se borrarían {0} ficheros de Dropbox ({1})', r.deleted, bytes(r.bytes))
    : T('no hay nada vencido en Dropbox');
};

$('#dbx-purgar-ya').onclick = async () => {
  const p = await post('/api/dropbox/purge', { apply: false });
  if (!p.deleted) { $('#dbx-accion').textContent = T('no hay nada vencido en Dropbox'); return; }
  if (!confirm(T('Se borrarán {0} ficheros de Dropbox ({1}).', p.deleted, bytes(p.bytes)) + '\n\n'
    + T('Seguirán en el NAS hasta que venzan allí. ¿Continuar?'))) return;
  const r = await post('/api/dropbox/purge', { apply: true });
  $('#dbx-accion').textContent = T('borrando {0} de Dropbox ({1}) en segundo plano', r.deleted, bytes(r.bytes));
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
      ${!e.video_id ? `<span class="badge izq sinvideo">${T('sin vídeo')}</span>`
        : e.gaps ? `<span class="badge izq aviso" title="${
            T('le faltan {0}s de grabación', (e.gap_seconds||0).toFixed(1))}">-${faltan(e.gap_seconds)}</span>` : ''}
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
    g.innerHTML = `<div class="vacio">${T('No hay eventos que cumplan estos filtros.')}</div>`;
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
      { t: T('cuándo'), v: (e) => new Date(e.start_time * 1000).toLocaleString() },
      { t: T('cámara'), v: (e) => e.camera },
      { t: T('etiqueta'), v: (e) => e.label || '—' },
      { t: T('dura'), n: 1, v: (e) => `${(e.duration || 0).toFixed(0)}s` },
      { t: T('vídeo'), v: (e) => e.video_id ? (e.gaps ? T('sí (-{0}s)', (e.gap_seconds||0).toFixed(0)) : T('sí')) : T('no') },
      { t: T('ocupa'), n: 1, v: (e) => bytes(e.bytes) },
      { t: T('motivo'), v: (e) => e.selected ? '' : T(e.reason || '') },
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
    $('#ev-total').textContent = T('buscando…');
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
      const b = el('button', 'ghost', T('Cargar más'));
      b.onclick = () => cargarEventos(true);
      $('#ev-mas').appendChild(b);
    } else if (EV.items.length) {
      $('#ev-mas').appendChild(el('span', 'note', T('no hay más eventos')));
    }
    if (!mas) {
      const c = await api(`/api/events/counts?${p}`).catch(() => null);
      if (mio === peticion) {
        $('#ev-total').textContent = !c ? ''
          : c.capped ? T('más de {0} eventos · {1}', c.events, bytes(c.bytes))
            : T('{0} eventos · {1}', c.events, bytes(c.bytes));
      }
    }
  } catch (e) {
    if (mio === peticion) {
      $('#ev-galeria').innerHTML = '<div class="vacio"></div>';
      $('#ev-galeria').firstChild.textContent = T('error: {0}', e.message);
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
  $('#fl-vista').textContent = EV.vista === 'galeria' ? T('Ver como tabla') : T('Ver como galería');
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
  catch (e) { $('#share-ruta').textContent = T('no se pudo leer: {0}', e.message); return; }

  const nav = $('#share-ruta'); nav.innerHTML = '';
  const raiz = el('span', 'crumb', T('(raíz)')); raiz.onclick = () => explorar('');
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
    { t: T('nombre'), v: (f) => f.nombre },
    { t: T('tamaño'), n: 1, v: (f) => f.dir ? '' : bytes(f.size) },
  ], filas);
  Array.from(tb.tBodies[0].rows).forEach((tr, i) => {
    const f = filas[i];
    if (f && f.dir) {
      tr.style.cursor = 'pointer';
      tr.onclick = () => explorar(r.path ? `${r.path}/${f.nombre}` : f.nombre);
    }
  });
  // Uno solo: cada carpeta que se abría dejaba otro aviso debajo.
  document.querySelectorAll('#share .recortado').forEach((x) => x.remove());
  if (r.truncated) $('#share-tabla').after(
    el('p', 'note recortado', T('listado recortado a 200 ficheros')));
}

// -- arranque --------------------------------------------------------------
(async function () {
  await cargarConfig().catch(() => {});
  avisoRetencion();
  try {
    const c = await api('/api/cameras');
    CAMARAS = c.cameras;
    CAMARAS.forEach(FVCharts.colorDe);     // siempre en el mismo orden
    chipsDe('#fl-camaras', CAMARAS);
    chipsDe('#fl-etiquetas', ['person', 'dog', 'cat', 'car']);
    chipsDe('#fl-horas', Array.from({ length: 24 },
      (_, h) => ({ valor: h, etiqueta: String(h).padStart(2, '0') })));
  } catch (_) {}
  try {
    const v = localStorage.getItem('fv_vista');
    if (v) { EV.vista = v; $('#fl-vista').textContent =
      v === 'galeria' ? T('Ver como tabla') : T('Ver como galería'); }
  } catch (_) {}
  abrirDesdeURL();
  pintarChips();
  cargarEstado();
  simular();
  setInterval(cargarEstado, 5000);
})();
