"""El servicio: escucha, archiva y purga, todo en un proceso.

Extraído del CLI para que el panel y la línea de órdenes compartan exactamente
el mismo motor, en vez de tener dos que se parecen.

La cola es de prioridad por «listo a las» porque un evento recién cerrado aún no
tiene grabación: Frigate escribe los segmentos de 10 s al cerrarlos, así que
ensamblar de inmediato deja a todos los vídeos sin su tramo final.
"""

from __future__ import annotations

import itertools
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field, replace

from . import db as dbm
from .config import Config
from .disk_mark import DiskMark
from .dropbox import DropboxClient, TokenStore
from .cloud_sync import CloudSync
from . import report as reportmod
from . import health as healthmod
from .alerts import AlertEngine
from .frigate_db import FrigateDb
from .ha import HaDiscovery, build_state
from .i18n import tr
from .monitor import Probe, QueueGrowth, check_archive, disk
from .mqtt import Event, EventListener, Will
from .mqtt import check_login as check_mqtt
from .pipeline import Pipeline
from .recovery import Recovery
from .retention import Purger
from .media import ThumbCache
from .simulator import Simulator
from .smb import SmbClient, SmbError
from .updates import UpdateChecker
from .version import VERSION

log = logging.getLogger(__name__)


@dataclass
class Counters:
    processed: int = 0
    archived_bytes: int = 0
    errors: int = 0
    dropped: int = 0
    last_dropped_at: float = 0.0
    skipped: int = 0
    gaps: int = 0
    gap_seconds: float = 0.0
    last_event_at: float = 0.0
    last_error: str = ""
    durations: list = field(default_factory=list)   # segundos por evento

    @property
    def median_duration(self) -> float:
        if not self.durations:
            return 0.0
        d = sorted(self.durations)
        return d[len(d) // 2]


class Service:
    def __init__(self, cfg: Config, *, workers: int = 3, queue_size: int = 500,
                 purge_interval: float = 900.0, dry_run: bool = False):
        self.cfg = cfg
        self.workers = workers
        self.purge_interval = purge_interval
        self.counters = Counters()
        self.started_at = 0.0
        self._stop = threading.Event()
        self.cloud_purge_now = threading.Event()      # pedida desde el panel
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._queue: queue.PriorityQueue = queue.PriorityQueue(maxsize=queue_size)
        self._seq = itertools.count()
        # Lo que ya está en la cola o procesándose. Sin esto el barrido volvía a
        # encolar cada minuto lo que aún no había terminado, y tres copias del
        # mismo evento gastaban tres intentos de una vez.
        self._inflight: set[str] = set()
        self._kick = threading.Event()      # despierta el barrido de reintentos
        self.last_purge: dict = {}

        cfg.settings.dry_run = dry_run
        self.store = dbm.Store(cfg.db_path)
        self.updates = UpdateChecker(self.store, enabled=cfg.update_check)
        self.smb = SmbClient(cfg.smb)
        self.pipeline = Pipeline(self.smb, self.store, cfg.video_filter, cfg.settings)
        self.listener: EventListener | None = None

        self.disk = DiskMark(self.store, cfg.settings.archive_dir)
        self.recovery = Recovery(self.store, self.pipeline, FrigateDb(
            self._open_share, share=cfg.smb.share, root=cfg.settings.frigate_root,
            path=cfg.frigate_db))

        raiz = f"{cfg.settings.frigate_root}/recordings"
        self.share_probe = Probe(lambda: self.smb.ping(raiz))
        self.nas_probe = Probe(lambda: None if self.cfg.settings.dry_run
                               else self._check_archive())
        self.pipeline.infra_check = self._infra_down
        self.pipeline.archive_check = self.disk.check
        self.queue_growth = QueueGrowth()

        self.dropbox = DropboxClient(TokenStore(cfg.dropbox_tokens_path))
        self.cloud = CloudSync(self.store, self.dropbox,
                               archive_dir=cfg.settings.archive_dir,
                               remote_root=cfg.cloud_remote_root,
                               retention_days=cfg.retention_days_cloud,
                               workers=cfg.cloud_workers)
        self.cloud.archive_ok = self.disk.ok
        self.last_upload: dict = {}
        self.pkce_verifier: str = ""
        self.ha: HaDiscovery | None = None
        self.last_ha_publish: float = 0.0
        self.thumbs = ThumbCache(os.path.join(os.path.dirname(cfg.db_path) or ".",
                                              "thumbs"))
        self.alerts = AlertEngine(publish=self._publish_alert, thresholds=cfg.health)
        self._tick_lock = threading.Lock()
        self._login_lock = threading.Lock()
        self.last_report: dict = {}

    # -- ciclo de vida -----------------------------------------------------

    def start(self) -> None:
        try:
            self.smb.connect()
        except SmbError as e:
            # Si el NAS arranca antes que el servidor de Frigate —tras un corte
            # de luz, por ejemplo— salir aquí dejaría el contenedor reiniciándose
            # en bucle, sin panel y sin nadie que avise.
            self.smb.connect_pending = True
            log.warning("se arranca sin la carpeta de Frigate: %s", e)
        self.started_at = time.time()
        for i in range(self.workers):
            t = threading.Thread(target=self._work, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        if self.cfg.cloud_enabled:
            t = threading.Thread(target=self._cloud_loop, name="cloud", daemon=True)
            t.start()
            self._threads.append(t)
        t = threading.Thread(target=self._retry_loop, name="retry", daemon=True)
        t.start()
        self._threads.append(t)
        for nombre, sonda in (("share", self.share_probe), ("nas", self.nas_probe)):
            # Un hilo por sonda: si una se queda colgada, la otra sigue mirando.
            t = threading.Thread(target=self._probe_loop, args=(sonda,),
                                 name=f"probe-{nombre}", daemon=True)
            t.start()
            self._threads.append(t)
        if self.purge_interval > 0:
            t = threading.Thread(target=self._purge_loop, name="purger", daemon=True)
            t.start()
            self._threads.append(t)
        t = threading.Thread(target=self._update_loop, name="updates", daemon=True)
        t.start()
        self._threads.append(t)
        will = (Will(topic=f"{self.cfg.ha_node_id}/availability")
                if self.cfg.ha_enabled else None)
        self.listener = EventListener(self.cfg.mqtt, self._on_event, will=will)
        self.listener.start()

        if self.cfg.ha_enabled:
            self.ha = HaDiscovery(self.listener.publish,
                                  prefix=self.cfg.ha_discovery_prefix,
                                  node_id=self.cfg.ha_node_id, version=VERSION,
                                  updates=self.cfg.update_check)
        t = threading.Thread(target=self._ha_loop, name="ha", daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        if self.listener:
            self.listener.stop()
        for t in self._threads:
            t.join(timeout=30)
        self.smb.close()
        self.dropbox.close()
        self.store.close()

    def wait_connected(self, timeout: float = 15.0) -> bool:
        return bool(self.listener and self.listener.wait_connected(timeout))

    # -- entrada de eventos ------------------------------------------------

    def _enqueue(self, ev: Event) -> bool:
        """Lo pone en la cola si no estaba ya. Falso si no cabe."""
        with self._lock:
            if ev.event_id in self._inflight:
                return True
            self._inflight.add(ev.event_id)
        try:
            self._queue.put_nowait((self.pipeline.ready_at(ev), next(self._seq), ev))
            return True
        except queue.Full:
            with self._lock:
                self._inflight.discard(ev.event_id)
            return False

    def _on_event(self, ev: Event) -> None:
        if self._enqueue(ev):
            return
        with self._lock:
            self.counters.dropped += 1
            self.counters.last_dropped_at = time.time()
        # Se apunta en la base para que lo recoja el barrido. Antes se tiraba sin
        # dejar rastro, y era un vídeo perdido del que nadie se enteraba.
        self.pipeline.register(ev)
        log.warning("cola llena: %s queda para después (el archivado no da abasto)",
                    ev.event_id)

    # -- vigilancia --------------------------------------------------------

    def _probe_loop(self, sonda: Probe, interval: float = 60.0) -> None:
        while True:
            sonda.run()
            if self._stop.wait(interval):
                break

    def _update_loop(self, interval: float = 60.0) -> None:
        while not self._stop.wait(interval):
            try:
                self.updates.step()
            except Exception:  # noqa: BLE001
                log.exception("fallo mirando si hay versión nueva")

    def _check_archive(self) -> None:
        self.disk.check()
        check_archive(self.cfg.settings.archive_dir)

    def _open_share(self, share: str) -> SmbClient:
        """Otro share del mismo servidor. Comparte la sesión del principal, así que
        no se cierra. Sin insistir: alguno puede no existir."""
        return SmbClient(replace(self.cfg.smb, share=share), retries=2, backoff=0.2)

    def set_login(self, which: str, username: str, password: str, path: str) -> None:
        """Cambia el usuario y la contraseña de `smb` o de `mqtt`, sin reiniciar.

        Se prueban antes de guardar: una errata aquí dejaría de archivar.
        """
        with self._login_lock:
            nueva = self.cfg.with_login(which, username, password)
            if which == "smb":
                self.smb.check_login(nueva, f"{self.cfg.settings.frigate_root}/recordings")
            else:
                check_mqtt(nueva)
            self.cfg.set_login(which, nueva, path)
            if which == "smb":
                self.smb.set_login(nueva)
                self.share_probe.run()
            elif self.listener:
                self.listener.set_login(nueva)
            self._kick.set()
            log.info("credenciales de %s cambiadas desde el panel", which)

    def scan_missing(self, *, days: float = 0.0, since_gap: bool = False) -> dict:
        with self._lock:
            en_cola = set(self._inflight)
        return self.recovery.scan(days=days, since_gap=since_gap, inflight=en_cola,
                                  retention_days=self.cfg.retention_days_nas).as_dict()

    def recover(self, plan_id: int) -> int:
        n = self.recovery.apply(plan_id)
        if n:
            self._kick.set()
        return n

    def _infra_down(self) -> str | None:
        """¿Hay algo caído ahora mismo que explique un fallo de archivado?"""
        if not self.share_probe.run():
            return tr("la carpeta de Frigate no responde ({0})",
                     self.share_probe.error)
        if not self.nas_probe.run():
            return tr("el NAS no responde ({0})", self.nas_probe.error)
        return None

    def health(self, status: dict | None = None) -> healthmod.Health:
        return healthmod.evaluate(status or self.status(fast=True), self.cfg.health)

    def retry_failures(self, ids: list[int] | None = None, *, dest: str = "") -> int:
        n = self.store.retry_failures(ids, dest=dest)
        if n:
            self._kick.set()
        return n

    def _work(self) -> None:
        while not self._stop.is_set():
            try:
                listo, n, ev = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            espera = listo - time.time()
            if espera > 0:
                try:
                    self._queue.put_nowait((listo, n, ev))
                except queue.Full:
                    # Entre sacarlo y devolverlo se llenó la cola. Esperar aquí
                    # podía dejar a todos los trabajadores parados a la vez, sin
                    # nadie que la vaciara: se deja para el barrido.
                    self.pipeline.register(ev)
                    with self._lock:
                        self._inflight.discard(ev.event_id)
                self._queue.task_done()
                self._stop.wait(min(espera, 1.0))
                continue
            try:
                t0 = time.time()
                out = self.pipeline.process(ev, retry=True)
                dt = time.time() - t0
                with self._lock:
                    c = self.counters
                    c.processed += 1
                    c.archived_bytes += out.bytes
                    c.gaps += out.gaps
                    c.gap_seconds += out.gap_seconds
                    c.last_event_at = time.time()
                    if out.error:
                        c.errors += 1
                        c.last_error = out.error
                    if out.skipped:
                        c.skipped += 1
                    c.durations.append(dt)
                    del c.durations[:-500]      # solo las últimas, para la mediana
            except Exception as e:  # noqa: BLE001 - un evento no tumba al trabajador
                with self._lock:
                    self.counters.errors += 1
                    self.counters.last_error = str(e)
                log.exception("fallo procesando %s", ev.event_id)
            finally:
                with self._lock:
                    self._inflight.discard(ev.event_id)
                self._queue.task_done()

    # -- la nube -----------------------------------------------------------

    def _cloud_loop(self, interval: float = 30.0) -> None:
        """Sube en tandas y purga de vez en cuando.

        En hilo aparte del archivado: una subida lenta no debe retrasar el
        recorte de los eventos que van llegando.

        Mientras quede cola no se espera entre tandas. Antes se dormían treinta
        segundos aunque hubiera miles de ficheros pendientes, y con una tanda de
        unos cien segundos eso tiraba a la basura casi un cuarto del tiempo de
        subida disponible.
        """
        proxima_purga = 0.0
        while not self._stop.is_set():
            borrando = False
            if not self.cloud.client.configured:
                if self._stop.wait(interval):
                    break
                continue
            try:
                self.cloud.retention_days = self.cfg.retention_days_cloud
                r = self.cloud.upload_batch(limit=self.cfg.cloud_batch)
                if r.uploaded or r.failed or r.skipped:
                    self.last_upload = {
                        "at": time.time(), "uploaded": r.uploaded, "bytes": r.bytes,
                        "skipped": r.skipped, "failed": r.failed,
                    }
                # Por lotes y sin esperarlos: la nube puede tardar minutos en borrar
                # mil ficheros, y lo recién grabado no tiene por qué esperar.
                pedida = self.cloud_purge_now.is_set()
                if ((pedida or time.time() >= proxima_purga) and not r.paused_until
                        and (pedida or not self.cfg.settings.dry_run)):
                    p = self.cloud.purge_step()
                    if p.deleted:
                        log.info("%s: %d vencidos borrados%s", self.cloud.client.title, p.deleted,
                                 ", quedan más" if p.more else "")
                    if p.errors:
                        log.warning("%s: %d sin borrar: %s", self.cloud.client.title,
                                    len(p.errors), p.errors[0])
                    if p.more:
                        continue
                    borrando = p.running
                    if not borrando:
                        self.cloud_purge_now.clear()
                        proxima_purga = time.time() + (60 if p.busy else 600 if p.errors
                                                       else 3600)

                # Encadenar tandas mientras haya trabajo y la nube no pida calma.
                hizo_algo = r.uploaded or r.skipped
                pendientes, _ = self.store.count_pending_upload()
                if hizo_algo and pendientes and not r.paused_until:
                    continue
            except Exception:  # noqa: BLE001
                log.exception("fallo en el ciclo de la nube")
            if self._stop.wait(min(interval, 10.0) if borrando else interval):
                break

    # -- purga periódica ---------------------------------------------------

    def _publish_alert(self, alerta: dict) -> None:
        """Publica el aviso para que Home Assistant pueda notificarlo.

        Sin retener: un aviso es algo que pasó, no un estado. Retenerlo haría
        que HA lo recibiera otra vez en cada reinicio como si acabara de ocurrir.
        """
        if self.listener and self.cfg.ha_enabled:
            import json as _json
            self.listener.publish(f"{self.cfg.ha_node_id}/alert",
                                  _json.dumps(alerta, ensure_ascii=False), qos=1)
        nivel = log.warning if alerta.get("active") else log.info
        nivel("aviso %s: %s — %s", "activo" if alerta.get("active") else "resuelto",
              alerta.get("title"), alerta.get("detail"))

    def report(self, days: float = 7.0) -> dict:
        r = reportmod.build(self.store, self.purger().forecast(), days=days)
        self.last_report = r
        return r

    def tick(self) -> dict:
        """Una pasada: calcula el estado, lo publica y avisa de lo que cambie."""
        with self._tick_lock:       # también la pide el panel tras una acción
            prev = self.purger().forecast()
            st = self.status(fast=True)
            estado = build_state(st, prev, self.today())
            self.alerts.update(st, prev)
            if self.ha and st["mqtt"]["connected"]:
                self.ha.publish_state(estado)
                self.ha.publish_update(st["update"])
                self.last_ha_publish = time.time()
            return estado

    def _ha_loop(self, interval: float = 30.0) -> None:
        """Anuncia los sensores y publica el estado.

        El anuncio se reintenta hasta que sale: al arrancar puede que MQTT aún
        no esté conectado, y sin anuncio HA no crea las entidades.
        """
        while not self._stop.wait(interval):
            # Sin MQTT no se puede publicar, pero sí evaluar: antes se saltaba la
            # pasada entera y el aviso de «sin conexión con Frigate» no llegaba a
            # existir justo cuando hacía falta.
            try:
                if (self.ha and not self.ha.announced
                        and self.listener and self.listener.connected.is_set()):
                    self.ha.announce()
                if self.listener and self.listener.connected.is_set():
                    self.recovery.heartbeat()
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("fallo publicando en Home Assistant")

    def today(self) -> dict:
        """Eventos y ficheros archivados desde la medianoche local."""
        with self.store._lock:
            r = self.store.conn.execute(
                "SELECT COUNT(*) eventos,"
                "       SUM(processed_at IS NOT NULL) archivados"
                "  FROM events"
                " WHERE start_time >= strftime('%s', date('now','localtime'), 'utc')"
            ).fetchone()
        return {"eventos": r["eventos"] or 0, "archivados": r["archivados"] or 0}

    def ha_state(self) -> dict:
        return build_state(self.status(), self.purger().forecast(), self.today())

    def _retry_loop(self, interval: float = 60.0) -> None:
        """Devuelve a la cola lo que quedó pendiente.

        Cubre dos casos, y el segundo es el que más daño hacía:

        1. El share estuvo un rato inaccesible y los eventos de esa ventana
           fallaron. Sin reintento se perderían por un problema de dos minutos.
        2. **El servicio se reinició.** La cola vive en memoria, así que un
           reinicio —una actualización, un corte de luz, el NAS arrancando— se
           lleva por delante todo lo encolado. Esos eventos están en la base de
           datos sin procesar y hay que recogerlos.

        La primera pasada va sin esperar, justo por el caso 2: al arrancar puede
        haber cientos de eventos esperando desde antes del reinicio.
        """
        from .mqtt import Event as Ev

        LOTE = 100
        primera = True
        espera = interval
        while primera or not self._stop.is_set():
            if not primera:
                self._kick.wait(espera)
                self._kick.clear()
                if self._stop.is_set():
                    break
            primera = False
            try:
                # Un margen antes de reintentar: si la causa sigue ahí, no tiene
                # sentido quemar intentos en los segundos siguientes al fallo.
                # Hueco para que un evento recién llegado lo procese la cola
                # normal y no lo duplique este barrido.
                filas = self.store.retryable_events(limit=LOTE, older_than=180.0)
                # Con mucho por recuperar, un minuto entre tandas es tiempo muerto.
                espera = min(interval, 10.0) if len(filas) == LOTE else interval
                nuevos = 0
                for r in filas:
                    with self._lock:
                        if r["event_id"] in self._inflight:
                            continue
                    # Si Frigate avisó de que no guardaba clip se respeta; los de
                    # antes de apuntarlo (NULL) se tratan como si lo tuvieran.
                    ev = Ev(r["event_id"], r["camera"], r["label"] or "",
                            r["start_time"], r["end_time"],
                            # El score no se guarda: si pasó el filtro, que no
                            # se quede fuera ahora por no saberlo.
                            1.0 if r["selected"] else 0.0, True,
                            r["has_clip"] != 0)
                    if not self._enqueue(ev):
                        break
                    nuevos += 1
                if nuevos:
                    log.info("reencolados %d evento(s) pendientes", nuevos)
            except Exception:  # noqa: BLE001
                log.exception("fallo en el ciclo de reintentos")

    def _purge_loop(self) -> None:
        # Una pasada al arrancar es tentadora, pero conviene dejar que el
        # servicio se asiente antes de borrar nada.
        while not self._stop.wait(self.purge_interval):
            try:
                self.run_purge(dry_run=self.cfg.settings.dry_run)
            except Exception:  # noqa: BLE001
                log.exception("fallo en la purga periódica")

    def purger(self) -> Purger:
        return Purger(self.store, self.cfg.settings.archive_dir,
                      retention_days=self.cfg.retention_days_nas,
                      max_bytes=self.cfg.max_bytes_nas)

    def run_purge(self, *, dry_run: bool = True) -> dict:
        if not dry_run and not self.nas_probe.run():
            # Con el disco desmontado todo parece borrado, y la purga cerraría el
            # registro de ficheros que siguen ahí.
            raise OSError(f"no se purga: el NAS no responde ({self.nas_probe.error})")
        p = self.purger()
        plan = p.plan()
        res = p.execute(plan, dry_run=dry_run)
        self.last_purge = {
            "at": time.time(), "dry_run": dry_run,
            "planned": len(plan.doomed), "deleted": res.deleted,
            "bytes_freed": res.bytes_freed, "errors": res.errors,
            "by_reason": plan.by_reason,
        }
        if not dry_run and res.deleted:
            log.info("purga: %d ficheros, %d bytes liberados", res.deleted, res.bytes_freed)
        if not dry_run:
            self.store.expire_failures(plan.cutoff)
        return self.last_purge

    def simulator(self) -> Simulator:
        return Simulator(self.store, pre_padding=self.cfg.settings.pre_padding,
                         post_padding=self.cfg.settings.post_padding)

    # -- estado ------------------------------------------------------------

    def status(self, *, fast: bool = False) -> dict:
        """Estado del servicio.

        Con `fast` no se consulta nada externo: lo usa el healthcheck, que tiene
        que contestar siempre y deprisa. Un chequeo de salud que depende de un
        servicio de fuera no mide si estamos vivos, mide si Dropbox contesta.
        """
        with self._lock:
            c = self.counters
            counters = {
                "processed": c.processed, "archived_bytes": c.archived_bytes,
                "errors": c.errors, "dropped": c.dropped, "skipped": c.skipped,
                "gaps": c.gaps, "gap_seconds": round(c.gap_seconds, 1),
                "last_error": c.last_error,
                "median_seconds": round(c.median_duration, 2),
                "last_event_at": c.last_event_at,
                "last_dropped_at": c.last_dropped_at,
            }
        lis = self.listener
        # Distinguir "no pasa nada" de "no me llega nada": el ritmo de eventos
        # varía de 2,4 mensajes/s a 0,07 según la hora, así que el silencio no
        # es por sí mismo un síntoma. La salud la dice la conexión.
        mqtt = {
            "connected": bool(lis and lis.connected.is_set()),
            "messages": lis.messages if lis else 0,
            "events": lis.events if lis else 0,
            "last_message_at": lis.last_message if lis else 0.0,
            "down_since": lis.down_since if lis else None,
            "rejected": lis.rejected if lis else "",
            "frigate_offline_since": lis.frigate_offline_since if lis else None,
        }
        nube = (self.cloud.status(fast=fast) if self.cfg.cloud_enabled
                else {"configured": False})
        if self.cfg.cloud_enabled:
            self.queue_growth.add(nube.get("pending") or 0)
            nube["queue_growth"] = self.queue_growth.as_dict()
        th = self.cfg.health
        st = {
            "uptime": time.time() - self.started_at if self.started_at else 0.0,
            "totals": self.store.totals(),
            "dry_run": self.cfg.settings.dry_run,
            "queue": self._queue.qsize(),
            "workers": self.workers,
            "counters": counters,
            "mqtt": mqtt,
            "failed_events": dict(zip(("retryable", "abandoned"),
                                      self.store.failed_event_counts())),
            "failures": self.store.failure_stats(burst_window=th.burst_minutes * 60),
            "last_archived_at": self.store.last_archived_at(),
            "share": self.share_probe.as_dict(),
            "nas": self.nas_probe.as_dict() | disk(self.cfg.settings.archive_dir)
                   | {"wrong_disk": self.disk.wrong},
            "recovery": self.recovery.status(),
            "update": self.updates.status(),
            "alerts": self.alerts.current,
            "last_purge": self.last_purge,
            "last_upload": self.last_upload,
            "cloud": nube,
        }
        st["health"] = healthmod.evaluate(st, th).as_dict()
        return st
