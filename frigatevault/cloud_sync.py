"""Cola de subida a la nube y su retención.

La nube es la copia reciente y accesible desde fuera; el NAS es el archivo
principal. Por eso **la nube retiene siempre menos que el NAS**: con esa regla el
NAS nunca puede purgar algo que solo estuviera en la nube, y desaparece toda la
maquinaria de invariantes que haría falta si pudiera ser al revés.

Consecuencia directa: si un fichero espera en la cola y su edad ya supera la
retención de la nube, no se sube. Subir para borrar acto seguido solo gasta la
subida, y durante un backfill eso puede ser mucho.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from .cloud import (CloudAuthError, CloudClient, CloudError, CloudFull,
                    CloudNetworkError, RateLimited)
from .db import Store
from .i18n import tr

log = logging.getLogger(__name__)

DIA = 86400.0


@dataclass
class UploadResult:
    uploaded: int = 0
    bytes: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    paused_until: float = 0.0     # si la nube pidió esperar
    network_errors: int = 0       # cortes de red: no cuentan como fallo del fichero


@dataclass
class CloudPurgeResult:
    deleted: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)
    more: bool = False          # queda más por borrar
    running: bool = False       # la nube sigue con el lote pedido
    busy: bool = False          # no dio abasto: repetir en un rato


class CloudSync:
    def __init__(self, store: Store, client: CloudClient, *,
                 archive_dir: str, remote_root: str = "/FrigateVault",
                 retention_days: int = 7, workers: int = 4):
        self.store = store
        self.client = client
        self.archive_dir = archive_dir
        # ¿Está el archivo en su sitio? Con el disco sin montar todo parece
        # borrado, y la cola entera se daría por omitida.
        self.archive_ok: Callable[[], bool] = lambda: os.path.isdir(self.archive_dir)
        self.remote_root = "/" + remote_root.strip("/")
        self.retention_days = retention_days
        # Subir de uno en uno desaprovecha la conexión: cada fichero gasta
        # latencia y negociación TLS sin transferir nada, y con clips de pocos
        # megas eso es la mitad del tiempo. En paralelo se solapan esas esperas.
        #
        # Cuántos van a la vez no se fija a mano: Dropbox aguanta lo que aguanta
        # —medido, con cuatro devolvía 429 tras media hora a tope— y ese límite
        # depende de la cuenta, la hora y la conexión. Así que el número se
        # ajusta solo: baja en cuanto Dropbox se queja y sube cuando lleva un
        # rato sin quejarse.
        self.max_workers = max(1, workers)
        # Se arranca con lo que se aprendió la última vez: si ayer se descubrió
        # que Dropbox aguanta seis, no tiene sentido volver a averiguarlo desde
        # cero —y a base de 429— cada vez que se reinicia el contenedor.
        self.workers = self._leer_ritmo_aprendido()
        self._quejas: list[float] = []      # cuándo llegó cada 429
        self._ultimo_ajuste = 0.0
        self.paused_until = 0.0
        self.last_error = ""
        self._borrado = None        # lote que Dropbox está borrando
        self.needs_authorization = False
        # Desde cuándo no se llega a Dropbox, y desde cuándo está lleno. Los
        # borra la primera llamada que sale bien.
        self.down_since: float | None = None
        self.full_since: float | None = None
        # Historial corto para saber si la cola se vacía o crece. Es la métrica
        # que decide si esta copia sirve de algo: una cola que crece sin fin
        # significa que lo de hoy no estará fuera de casa nunca.
        self._muestras: list[tuple[float, int, int]] = []   # (t, subidos, cola)

    def remote_path(self, rel_path: str) -> str:
        return f"{self.remote_root}/{rel_path.lstrip('/')}"

    # -- subida ------------------------------------------------------------

    def _upload_one(self, row, corte: float) -> tuple[str, int, str]:
        """Sube un fichero. `(resultado, bytes, mensaje)`.

        Se ejecuta en varios hilos a la vez, así que no toca estado compartido:
        devuelve lo que pasó y quien coordina decide.
        """
        if row.event_time < corte:
            # Ya habría vencido: subirlo sería gastar la subida para borrarlo en
            # el siguiente ciclo.
            self.store.mark_upload_skipped(
                row.id, f"más viejo que la retención de {self.client.title} ({self.retention_days} d)")
            return "skipped", 0, ""

        local = os.path.join(self.archive_dir, row.rel_path)
        if not os.path.exists(local):
            if not self.archive_ok():
                return "nas", 0, "el NAS no responde"
            self.store.mark_upload_skipped(row.id, "ya no está en el NAS")
            return "skipped", 0, ""

        destino = self.remote_path(row.rel_path)
        try:
            self.client.upload(local, destino)
            self.store.mark_uploaded(row.id, destino, self.client.kind)
            return "ok", row.size or 0, ""
        except RateLimited as e:
            return "ratelimited", 0, str(e.retry_after)
        except CloudAuthError as e:
            return "auth", 0, str(e)
        except CloudNetworkError as e:
            return "network", 0, str(e)
        except CloudFull as e:
            return "full", 0, str(e)
        except (CloudError, OSError) as e:
            if isinstance(e, OSError) and not self.archive_ok():
                return "nas", 0, "el NAS no responde"
            self.store.mark_upload_failed(row.id, str(e), self.client.kind)
            return "failed", 0, f"{row.rel_path}: {e}"

    def upload_batch(self, limit: int = 25, *, now: float | None = None) -> UploadResult:
        now = time.time() if now is None else now
        res = UploadResult()
        if not self.client.configured:
            return res
        if now < self.paused_until:
            res.paused_until = self.paused_until
            return res

        corte = now - self.retention_days * DIA
        filas = self.store.files_pending_upload(limit=limit)
        if not filas:
            return res

        lock = threading.Lock()
        parar = threading.Event()
        corte_contado = False

        def trabajo(row):
            if parar.is_set():
                return None
            return row, self._upload_one(row, corte)

        # Dropbox no lleva bien que se escriba mientras borra un lote: contesta
        # «too_many_write_operations» a los dos.
        tope = min(self.workers, self.MIN_WORKERS) if self._borrado else self.workers
        activos = max(1, min(tope, len(filas)))
        with ThreadPoolExecutor(max_workers=activos) as pool:
            for salida in pool.map(trabajo, filas):
                if salida is None:
                    continue
                row, (estado, size, msg) = salida
                with lock:
                    if estado == "ok":
                        res.uploaded += 1
                        res.bytes += size
                        self.last_error = ""
                        self.down_since = self.full_since = None
                        self.needs_authorization = False
                    elif estado == "skipped":
                        res.skipped += 1
                    elif estado == "failed":
                        res.failed += 1
                        res.errors.append(msg)
                        self.last_error = msg
                        self.down_since = None      # contestó: red hay
                    elif estado == "ratelimited":
                        # Dropbox marca el ritmo: se para la tanda entera, no
                        # solo este fichero. Insistir con el resto empeora.
                        self.paused_until = time.time() + float(msg or 60)
                        res.paused_until = self.paused_until
                        self.last_error = tr("{0} pide esperar {1}s", self.client.title, msg)
                        self._bajar_ritmo()
                        parar.set()
                    elif estado == "network":
                        # Un corte no es culpa del fichero: no gasta sus
                        # reintentos. Con la red caída, ocho hilos agotarían
                        # los cinco intentos de toda la cola en minutos y la
                        # dejarían entera como «atascada». Se para la tanda y se
                        # espera un poco.
                        res.network_errors += 1
                        self.down_since = self.down_since or time.time()
                        self.paused_until = time.time() + self.PAUSA_RED
                        res.paused_until = self.paused_until
                        self.last_error = tr("{0}; se reintenta en {1:.0f}s", msg, self.PAUSA_RED)
                        # Cuenta como queja, pero una por tanda: los ocho hilos
                        # que caen a la vez por el mismo corte son un solo
                        # suceso. Si los cortes se repiten a menudo, subir menos
                        # a la vez suele ser justo lo que hace falta.
                        if not corte_contado:
                            corte_contado = True
                            self._bajar_ritmo()
                        parar.set()
                    elif estado == "full":
                        # Cada fichero que se intentara gastaría sus reintentos
                        # contra la misma pared.
                        self.full_since = self.full_since or time.time()
                        self.down_since = None
                        self.paused_until = time.time() + self.PAUSA_LLENO
                        res.paused_until = self.paused_until
                        self.last_error = msg
                        parar.set()
                    elif estado == "nas":
                        self.last_error = msg      # lo vigila su propia sonda
                        parar.set()
                    elif estado == "auth":
                        self.last_error = msg
                        self.needs_authorization = True
                        parar.set()

        if not parar.is_set() and res.uploaded:
            self._subir_ritmo()
        return res

    # -- ajuste del paralelismo -------------------------------------------

    PAUSA_RED = 60.0            # tras un corte de red, antes de reintentar
    PAUSA_LLENO = 600.0         # sin espacio: la purga corre cada hora
    MIN_WORKERS = 2
    VENTANA_QUEJAS = 600.0      # diez minutos
    QUEJAS_PARA_BAJAR = 3
    CALMA_PARA_SUBIR = 420.0    # siete minutos sin una sola queja

    @property
    def _clave_ritmo(self) -> str:
        """Uno por servicio: lo que aguanta uno no dice nada de otro."""
        return f"{self.client.kind}_workers"

    def _leer_ritmo_aprendido(self) -> int:
        try:
            v = int(self.store.get_state(self._clave_ritmo, "") or 0)
        except (ValueError, TypeError):
            v = 0
        if v < 1:
            return self.max_workers
        # El techo puede haber cambiado en la configuración desde entonces.
        return min(max(v, self.MIN_WORKERS), self.max_workers)

    def _guardar_ritmo(self) -> None:
        try:
            self.store.set_state(self._clave_ritmo, str(self.workers))
        except Exception:  # noqa: BLE001 - recordar es una comodidad, no crítico
            log.debug("no se pudo guardar el ritmo aprendido", exc_info=True)

    def _bajar_ritmo(self, *, now: float | None = None) -> None:
        """Reacciona a que las quejas sean **frecuentes**, no a cada una.

        El límite de Dropbox va por volumen en el tiempo, no por cuántas
        conexiones abras: bajar el paralelismo no evita el 429, solo hace ir más
        lento. Restar un hilo por cada queja hundió el ritmo de ocho a uno en dos
        minutos sin arreglar nada —y allí se quedó, porque para volver a subir
        pedía una racha perfecta que ya no llegaba nunca—.

        Así que solo se baja si llegan varias quejas seguidas en poco rato, que
        es la señal de que de verdad vamos demasiado deprisa.
        """
        if self._borrado:
            return                      # es por el borrado, no por ir deprisa
        now = time.time() if now is None else now
        self._quejas.append(now)
        self._quejas = [q for q in self._quejas if now - q <= self.VENTANA_QUEJAS]
        if len(self._quejas) < self.QUEJAS_PARA_BAJAR:
            return
        if now - self._ultimo_ajuste < self.VENTANA_QUEJAS / 2:
            return                      # ya se bajó hace poco: dar tiempo a ver
        if self.workers > self.MIN_WORKERS:
            self.workers -= 1
            self._ultimo_ajuste = now
            self._quejas.clear()
            log.info("%s se queja a menudo: se baja a %d subidas en paralelo",
                     self.client.title, self.workers)
            self._guardar_ritmo()

    def _subir_ritmo(self, *, now: float | None = None) -> None:
        """Tras un rato largo sin una sola queja, se prueba a ir más rápido."""
        now = time.time() if now is None else now
        self._quejas = [q for q in self._quejas if now - q <= self.VENTANA_QUEJAS]
        if self._quejas:
            return                      # todavía hay quejas recientes
        if now - self._ultimo_ajuste < self.CALMA_PARA_SUBIR:
            return
        if self.workers < self.max_workers:
            self.workers += 1
            self._ultimo_ajuste = now
            log.info("%s aguanta: se sube a %d subidas en paralelo",
                     self.client.title, self.workers)
            self._guardar_ritmo()

    # -- retención ---------------------------------------------------------

    # Lo que se espera a un lote antes de darlo por perdido.
    PLAZO_BORRADO = 1800.0

    def _vencidos(self, now: float, limit: int = 0) -> tuple[list, list[str]]:
        filas = self.store.files_in_cloud_older_than(
            now - self.retention_days * DIA, self.client.kind, limit=limit)
        return filas, [self.store.cloud_path(r.id) or self.remote_path(r.rel_path)
                       for r in filas]

    def _anotar_borrados(self, res: CloudPurgeResult, filas, rutas, errores) -> None:
        # Los que Dropbox no pudo atender en ese momento siguen vencidos: salen
        # en el siguiente lote.
        res.busy = any(self.client.is_busy(e) for e in errores)
        hechos = [r for r, e in zip(filas, errores) if not e]
        self.store.mark_cloud_purged([r.id for r in hechos])
        self.down_since = None
        res.deleted += len(hechos)
        res.bytes += sum(r.size or 0 for r in hechos)
        res.errors += [f"{p}: {e}" for p, e in zip(rutas, errores)
                       if e and not self.client.is_busy(e)]

    def purge(self, *, dry_run: bool = True, now: float | None = None) -> CloudPurgeResult:
        """Borra de la nube todo lo vencido, esperando a que acabe."""
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        res = CloudPurgeResult()
        if not self.client.configured:
            return res
        filas, rutas = self._vencidos(now)
        if dry_run:
            res.deleted, res.bytes = len(filas), sum(r.size or 0 for r in filas)
            return res

        n = self.client.MAX_LOTE
        for i in range(0, len(filas), n):
            try:
                errores = self.client.delete_batch(rutas[i:i + n])
            except RateLimited as e:
                self.paused_until = time.time() + e.retry_after
                break
            except CloudError as e:
                # Lo pendiente queda para la próxima; insistir con el resto solo
                # encadenaría el mismo fallo.
                res.errors.append(str(e))
                break
            self._anotar_borrados(res, filas[i:i + n], rutas[i:i + n], errores)
        return res

    def purge_step(self, *, now: float | None = None, limit: int = 1000) -> CloudPurgeResult:
        """Un paso de la purga, sin esperar a Dropbox: pide un lote, o mira cómo
        va el que ya pidió. Así las subidas no se paran mientras borra.

        `running`: hay un lote a medias, volver a llamar. `more`: ese acabó y
        queda más. Si se reinicia a mitad de un lote se vuelve a pedir, y lo ya
        borrado cuenta como borrado.
        """
        now = time.time() if now is None else now
        res = CloudPurgeResult()
        if not self.client.configured:
            return res
        try:
            if self._borrado is None:
                filas, rutas = self._vencidos(now, limit)
                if not filas:
                    return res
                job, errores = self.client.delete_start(rutas)
                if errores is None:
                    self._borrado = (job, filas, rutas, time.time())
            else:
                job, filas, rutas, desde = self._borrado
                errores = self.client.delete_check(job, len(rutas))
                if errores is None and time.time() - desde > self.PLAZO_BORRADO:
                    raise CloudError(tr("{0} no terminó de borrar a tiempo",
                                        self.client.title))
        except RateLimited as e:
            self.paused_until = time.time() + e.retry_after
            res.running = True
            return res
        except CloudNetworkError as e:
            # El corte es nuestro: el lote sigue andando en Dropbox.
            res.errors.append(str(e))
            res.running = self._borrado is not None
            return res
        except CloudError as e:
            self._borrado = None
            res.busy = self.client.is_busy(str(e))
            if not res.busy:
                res.errors.append(str(e))
            return res
        if errores is None:
            res.running = True
            return res
        self._borrado = None
        self._anotar_borrados(res, filas, rutas, errores)
        # Sin avance no se pide otra vuelta: sería insistir contra una pared.
        res.more = len(filas) >= limit and res.deleted > 0
        return res

    # -- estado ------------------------------------------------------------

    def trend(self, pendientes: int, subidos: int, *, now: float | None = None) -> dict:
        """Hacia dónde va la cola: se vacía, crece o está parada."""
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        self._muestras.append((now, subidos, pendientes))
        # Media móvil de un cuarto de hora: por debajo, el ruido de una tanda
        # suelta haría parecer que la cola crece cuando solo respiraba.
        self._muestras = [m for m in self._muestras if now - m[0] <= 900][-60:]
        if len(self._muestras) < 2:
            return {"known": False}

        t0, s0, c0 = self._muestras[0]
        minutos = (now - t0) / 60
        if minutos < 1:
            return {"known": False}

        subidos_min = (subidos - s0) / minutos
        cambio_min = (pendientes - c0) / minutos
        out = {"known": True, "uploads_per_min": round(subidos_min, 1),
               "queue_change_per_min": round(cambio_min, 1)}
        if cambio_min < -0.1:
            out["draining"] = True
            out["minutes_to_empty"] = round(pendientes / abs(cambio_min))
        elif cambio_min > 0.1:
            # Lo que de verdad hay que ver venir: entra más de lo que sale.
            out["draining"] = False
            out["warning"] = (tr("la cola crece: entran más ficheros de los que se suben, y el "
                                "retraso no dejará de aumentar"))
        else:
            out["draining"] = None
        return out

    def status(self, *, fast: bool = False) -> dict:
        """Estado de la copia. Con `fast` no toca la red en absoluto."""
        pend, atascados = self.store.count_pending_upload()
        t = self.store.cloud_totals(self.client.kind)
        out = {
            "kind": self.client.kind,
            "title": self.client.title,
            "configured": self.client.configured,
            "account": self.client.account_name,
            "remote_root": self.remote_root,
            "retention_days": self.retention_days,
            "pending": pend,
            "stuck": atascados,
            "files": t["files"],
            "bytes": t["bytes"],
            "oldest": t["oldest"],
            "paused_until": self.paused_until,
            "last_error": self.last_error,
            "needs_authorization": self.needs_authorization,
            "down_since": self.down_since,
            "full_since": self.full_since,
            "trend": self.trend(pend, t["files"]),
            "workers": self.workers,
            "max_workers": self.max_workers,
        }
        # Con Dropbox caído, preguntarle el espacio dejaría el panel esperando un
        # tiempo de espera entero cada cinco segundos.
        if self.client.configured and not fast and not self.down_since:
            try:
                out["space"] = self.client.space_usage()
            except CloudError as e:
                out["space"] = None
                out["last_error"] = str(e)
        return out
