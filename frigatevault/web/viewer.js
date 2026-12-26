'use strict';

/* Reproductor de eventos.
 *
 * `<video>` nativo, sin librerías: los clips son MP4 con H.264 y `faststart`,
 * que reproduce cualquier navegador y permite empezar sin descargar el fichero
 * entero. El servidor responde a `Range`, así que saltar por el vídeo funciona
 * de verdad y no hay que implementar streaming.
 *
 * Los controles propios existen por dos cosas que los nativos no dan: velocidad
 * hasta 4x —revisar ocho minutos a 1x no lo hace nadie— y los huecos pintados
 * sobre la línea de tiempo, para que un corte se entienda en vez de asustar. */

(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const VELOCIDADES = [0.25, 0.5, 1, 1.5, 2, 3, 4];

  let estado = {
    lista: [],        // eventos del contexto actual, para anterior/siguiente
    indice: -1,
    zoom: 1, dx: 0, dy: 0,
    onNecesitaMas: null,
  };

  const fmt = (s) => {
    if (!isFinite(s)) return '0:00';
    const m = Math.floor(s / 60), r = Math.floor(s % 60);
    return `${m}:${String(r).padStart(2, '0')}`;
  };
  const fecha = (t) => new Date(t * 1000).toLocaleString();

  function html(ev) {
    const dur = ev.duration || 0;
    return `
      <header>
        <div>
          <div class="titulo">${ev.camera} · ${ev.label || T('sin etiqueta')}</div>
          <div class="meta">${fecha(ev.start_time)} · ${dur.toFixed(0)}s${
            ev.gaps ? ' · ' + T('le faltan {0}s de grabación', (ev.gap_seconds || 0).toFixed(0)) : ''}</div>
        </div>
        <button class="ghost cierra" data-a="cerrar">${T('Cerrar')} ✕</button>
      </header>
      <div class="escena" id="v-escena">
        ${ev.video_id
          ? `<video id="v-video" playsinline preload="metadata"
                    poster="${ev.snapshot_id ? `/api/thumb/${ev.snapshot_id}` : ''}"
                    src="/api/media/${ev.video_id}"></video>`
          : ev.snapshot_id
            ? `<img class="grande" src="/api/media/${ev.snapshot_id}" alt="">`
            : `<p class="dim">${T('Este evento no tiene ni vídeo ni imagen.')}</p>`}
      </div>
      <div class="barra">
        ${ev.video_id ? `
        <div class="linea" id="v-linea">
          <div class="pista"><div class="avance" id="v-avance"></div><div id="v-huecos"></div></div>
        </div>` : ''}
        <div class="mandos">
          <button data-a="prev" title="${T('Anterior (P)')}">‹ ${T('Anterior')}</button>
          ${ev.video_id ? `
          <button data-a="play" id="v-play" title="${T('Reproducir o pausar (espacio)')}">▶</button>
          <button data-a="-5" title="${T('Atrás 5s (←)')}">-5s</button>
          <button data-a="-frame" title="${T('Fotograma atrás (,)')}">◀|</button>
          <button data-a="+frame" title="${T('Fotograma adelante (.)')}">|▶</button>
          <button data-a="+5" title="${T('Adelante 5s (→)')}">+5s</button>
          <span class="tiempo" id="v-tiempo">0:00 / 0:00</span>
          <select id="v-vel" title="${T('Velocidad')}">
            ${VELOCIDADES.map((v) => `<option value="${v}"${v === 1 ? ' selected' : ''}>${v}×</option>`).join('')}
          </select>
          <button data-a="loop" id="v-loop" title="${T('Repetir en bucle')}">${T('Bucle')}</button>
          <button data-a="mute" id="v-mute" title="${T('Silencio (M)')}">🔊</button>
          <button data-a="captura" title="${T('Guardar el fotograma actual como imagen')}">${T('Fotograma')}</button>
          <button data-a="zoom-" title="${T('Alejar')}">−</button>
          <button data-a="zoom+" title="${T('Acercar (rueda del ratón)')}">+</button>
          <button data-a="full" title="${T('Pantalla completa (F)')}">⛶</button>` : ''}
          <button data-a="star" id="v-star" title="${T('Marcar: la purga no lo tocará')}">
            ${ev.starred ? T('★ Marcado') : T('☆ Marcar')}</button>
          <button data-a="enlace" title="${T('Copiar enlace directo a este evento')}">${T('Enlace')}</button>
          <button data-a="descargar" title="${T('Descargar (D)')}">${T('Descargar')}</button>
          <button data-a="next" title="${T('Siguiente (N)')}">${T('Siguiente')} ›</button>
        </div>
        <div class="ayuda">${T('espacio reproducir · ← → saltar 5s · , . fotograma · ↑ ↓ velocidad · F pantalla completa · M silencio · D descargar · P/N anterior y siguiente · Esc cerrar')}</div>
      </div>`;
  }

  function pintarHuecos(ev, video) {
    // Los huecos vienen en segundos totales, no con sus posiciones exactas: se
    // marca el tramo final, que es donde caen casi siempre —Frigate recorta el
    // margen posterior del evento antes que ninguna otra cosa—.
    const cont = $('#v-huecos');
    if (!cont || !ev.gaps || !video.duration) return;
    const falta = Math.min(ev.gap_seconds || 0, video.duration);
    const ancho = 100 * falta / video.duration;
    cont.innerHTML = `<div class="hueco" style="right:0; width:${ancho.toFixed(2)}%"
      title="${T('Faltan {0}s que Frigate ya no tenía', falta.toFixed(1))}"></div>`;
  }

  function abrir(ev, opciones = {}) {
    const caja = $('#visor');
    estado.zoom = 1; estado.dx = 0; estado.dy = 0;
    if (opciones.lista) estado.lista = opciones.lista;
    if (opciones.onNecesitaMas) estado.onNecesitaMas = opciones.onNecesitaMas;
    estado.indice = estado.lista.findIndex((x) => x.event_id === ev.event_id);
    estado.actual = ev;

    caja.innerHTML = html(ev);
    caja.hidden = false;
    document.body.style.overflow = 'hidden';
    history.replaceState(null, '', `#evento=${encodeURIComponent(ev.event_id)}`);

    const video = $('#v-video');
    if (video) {
      video.addEventListener('error', async () => {
        // Un fallo del vídeo casi siempre es la sesión caducada, no el fichero:
        // el `<video>` no distingue un 401 de un MP4 roto y dice "Format error".
        const a = await fetch('/api/auth').then((r) => r.json()).catch(() => null);
        if (a && a.required && !a.authenticated) { location.reload(); return; }
        avisar(T('No se pudo reproducir este clip'), true);
      });
      video.addEventListener('loadedmetadata', () => pintarHuecos(ev, video));
      video.addEventListener('timeupdate', () => {
        const p = video.duration ? 100 * video.currentTime / video.duration : 0;
        $('#v-avance').style.width = `${p}%`;
        $('#v-tiempo').textContent = `${fmt(video.currentTime)} / ${fmt(video.duration)}`;
      });
      video.addEventListener('play', () => { $('#v-play').textContent = '❚❚'; });
      video.addEventListener('pause', () => { $('#v-play').textContent = '▶'; });
      video.play().catch(() => {});   // algunos navegadores exigen un gesto

      $('#v-vel').onchange = (e) => { video.playbackRate = Number(e.target.value); };
      $('#v-linea').onclick = (e) => {
        const r = e.currentTarget.getBoundingClientRect();
        video.currentTime = ((e.clientX - r.left) / r.width) * video.duration;
      };
      montarZoom(video);
    }

    caja.querySelectorAll('[data-a]').forEach((b) => {
      b.onclick = () => accion(b.dataset.a);
    });
  }

  function montarZoom(video) {
    const escena = $('#v-escena');
    const aplica = () => {
      video.style.transform = `scale(${estado.zoom}) translate(${estado.dx}px, ${estado.dy}px)`;
      escena.classList.toggle('zoom', estado.zoom > 1);
    };
    escena.addEventListener('wheel', (e) => {
      e.preventDefault();
      estado.zoom = Math.min(6, Math.max(1, estado.zoom * (e.deltaY < 0 ? 1.15 : 0.87)));
      if (estado.zoom === 1) { estado.dx = estado.dy = 0; }
      aplica();
    }, { passive: false });

    let arrastrando = false, x0 = 0, y0 = 0;
    escena.addEventListener('mousedown', (e) => {
      if (estado.zoom <= 1) return;
      arrastrando = true; x0 = e.clientX; y0 = e.clientY;
      escena.classList.add('arrastrando');
    });
    addEventListener('mousemove', (e) => {
      if (!arrastrando) return;
      estado.dx += (e.clientX - x0) / estado.zoom;
      estado.dy += (e.clientY - y0) / estado.zoom;
      x0 = e.clientX; y0 = e.clientY;
      aplica();
    });
    addEventListener('mouseup', () => {
      arrastrando = false; escena.classList.remove('arrastrando');
    });
    estado.aplicaZoom = aplica;
  }

  async function accion(a) {
    const video = $('#v-video'), ev = estado.actual;
    switch (a) {
      case 'cerrar': cerrar(); break;
      case 'play': video && (video.paused ? video.play() : video.pause()); break;
      case '-5': if (video) video.currentTime -= 5; break;
      case '+5': if (video) video.currentTime += 5; break;
      // 1/25 s: los clips de Frigate van a 25 fps en esta instalación. No es
      // exacto para otras, pero mueve un fotograma arriba o abajo, que es lo
      // que se busca al mirar un detalle.
      case '-frame': if (video) { video.pause(); video.currentTime -= 1 / 25; } break;
      case '+frame': if (video) { video.pause(); video.currentTime += 1 / 25; } break;
      case 'mute':
        if (video) { video.muted = !video.muted; $('#v-mute').textContent = video.muted ? '🔇' : '🔊'; }
        break;
      case 'loop':
        if (video) { video.loop = !video.loop; $('#v-loop').classList.toggle('on', video.loop); }
        break;
      case 'full':
        if (video) (document.fullscreenElement ? document.exitFullscreen()
                                               : video.requestFullscreen()).catch?.(() => {});
        break;
      case 'zoom+': estado.zoom = Math.min(6, estado.zoom * 1.3); estado.aplicaZoom?.(); break;
      case 'zoom-':
        estado.zoom = Math.max(1, estado.zoom / 1.3);
        if (estado.zoom === 1) { estado.dx = estado.dy = 0; }
        estado.aplicaZoom?.(); break;
      case 'captura': capturar(video, ev); break;
      case 'descargar': descargar(ev); break;
      case 'enlace': copiarEnlace(ev); break;
      case 'star': await marcar(ev); break;
      case 'prev': mover(-1); break;
      case 'next': mover(1); break;
    }
  }

  function capturar(video, ev) {
    if (!video) return;
    // Se captura el fotograma completo, no lo que se ve con el zoom puesto: si
    // te has acercado a una matrícula, sigues queriendo la imagen entera para
    // recortarla luego, no un recorte ya hecho a ojo.
    const c = document.createElement('canvas');
    c.width = video.videoWidth; c.height = video.videoHeight;
    c.getContext('2d').drawImage(video, 0, 0);
    const a = document.createElement('a');
    a.download = `${ev.camera} ${sello(ev.start_time)} +${video.currentTime.toFixed(1)}s.png`;
    a.href = c.toDataURL('image/png');
    a.click();
  }

  /* Fecha y hora locales para el nombre del fichero.
   *
   * `toISOString()` da UTC, y un fichero llamado "14-27-26" cuando el suceso fue
   * a las 11:27 desconcierta a quien lo abre tres meses después. El resto del
   * panel —y el nombre con que se descarga el vídeo— van en hora local. */
  function sello(epoch) {
    const d = new Date(epoch * 1000);
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
         + ` ${p(d.getHours())}-${p(d.getMinutes())}-${p(d.getSeconds())}`;
  }

  function descargar(ev) {
    const id = ev.video_id || ev.snapshot_id;
    if (id) location.href = `/api/media/${id}/download`;
  }

  async function copiarEnlace(ev) {
    const url = `${location.origin}/#evento=${encodeURIComponent(ev.event_id)}`;
    try {
      await navigator.clipboard.writeText(url);
      avisar(T('Enlace copiado'));
    } catch (_) {
      // El portapapeles necesita contexto seguro y esto va por http en la red
      // local: si no se puede, al menos se enseña para copiarlo a mano.
      prompt(T('Copia el enlace:'), url);
    }
  }

  async function marcar(ev) {
    const nuevo = !ev.starred;
    try {
      const r = await fetch(`/api/events/${encodeURIComponent(ev.event_id)}/star`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ starred: nuevo }),
      }).then((x) => x.json());
      ev.starred = nuevo;
      $('#v-star').textContent = nuevo ? T('★ Marcado') : T('☆ Marcar');
      avisar(nuevo ? T('Marcado: la purga no lo tocará') : T('Desmarcado'));
      if (r.stats && r.stats.warning) avisar(r.stats.warning, true);
      document.dispatchEvent(new CustomEvent('fv:marcado',
        { detail: { event_id: ev.event_id, starred: nuevo } }));
    } catch (_) { avisar(T('No se pudo marcar'), true); }
  }

  function mover(d) {
    const i = estado.indice + d;
    if (i < 0) return;
    if (i >= estado.lista.length) {
      // Al final de lo cargado se piden más: revisar una tanda entera no
      // debería obligar a volver a la lista y buscar dónde te quedaste.
      estado.onNecesitaMas?.().then((mas) => {
        if (mas && estado.lista.length > i) abrir(estado.lista[i]);
      });
      return;
    }
    abrir(estado.lista[i]);
  }

  function avisar(texto, malo = false) {
    const d = document.createElement('div');
    d.textContent = texto;
    d.style.cssText = `position:fixed;bottom:22px;left:50%;transform:translateX(-50%);
      background:${malo ? '#b42318' : '#1f2933'};color:#fff;padding:9px 16px;
      border-radius:8px;z-index:200;font-size:13px;box-shadow:0 4px 16px rgba(0,0,0,.4)`;
    document.body.appendChild(d);
    setTimeout(() => d.remove(), 2600);
  }

  function cerrar() {
    const caja = $('#visor');
    caja.hidden = true; caja.innerHTML = '';
    document.body.style.overflow = '';
    history.replaceState(null, '', location.pathname);
  }

  addEventListener('keydown', (e) => {
    if ($('#visor').hidden) return;
    if (['INPUT', 'SELECT', 'TEXTAREA'].includes(e.target.tagName)) return;
    const video = $('#v-video');
    const teclas = {
      ' ': 'play', k: 'play', Escape: 'cerrar', ArrowLeft: '-5', ArrowRight: '+5',
      j: '-5', l: '+5', ',': '-frame', '.': '+frame', f: 'full', m: 'mute',
      d: 'descargar', p: 'prev', n: 'next', s: 'star',
    };
    const a = teclas[e.key] || teclas[e.key.toLowerCase()];
    if (a) { e.preventDefault(); accion(a); return; }
    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && video) {
      e.preventDefault();
      const i = VELOCIDADES.indexOf(Number($('#v-vel').value));
      const j = Math.min(VELOCIDADES.length - 1, Math.max(0, i + (e.key === 'ArrowUp' ? 1 : -1)));
      $('#v-vel').value = VELOCIDADES[j];
      video.playbackRate = VELOCIDADES[j];
      avisar(`${VELOCIDADES[j]}×`);
    }
  });

  window.FVViewer = { abrir, cerrar };
})();
