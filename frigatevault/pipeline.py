"""Orquestador: de un evento de Frigate a un fichero archivado.

Une las piezas —filtro, ensamblador, copia de snapshots y registro— y es el único
sitio que decide qué se guarda. Todo pasa por aquí para que el estado de la base
de datos y lo que hay en disco no puedan divergir.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Callable

from . import db as dbm
from .assembler import AssemblyError, Plan, SourceUnusable, assemble, plan_event
from .filters import VideoFilter
from .mqtt import Event
from .paths import archive_path
from .i18n import N_, tr
from .smb import SmbClient, SmbError, SmbUnavailable

# Se guarda en español y se traduce al mostrarlo.
SIN_GRABACION = N_("sin grabación disponible")

# Pasada una hora del suceso, un segmento a medias ya no se va a terminar.
ORIGEN_DEFINITIVO = 3600.0

log = logging.getLogger(__name__)


@dataclass
class Settings:
    frigate_root: str = "frigate"
    archive_dir: str = "./archive"
    pre_padding: float = 5.0
    post_padding: float = 5.0
    # Frigate escribe los segmentos de 10 s al cerrarlos, con su latencia. Si se
    # ensambla nada más recibir el `end`, los últimos segundos de la ventana caen
    # en segmentos que aún no existen y TODOS los vídeos salen con un hueco al
    # final. Verificado en directo: el mismo evento pasaba de 1 hueco a 100 % de
    # cobertura un minuto después. Hay que dejarlo reposar.
    settle_delay: float = 30.0
    keep_snapshots: bool = True
    keep_clean_copies: bool = False   # webp además del jpg; solo Frigate <= 0.17
    precise: bool = False
    dry_run: bool = False


@dataclass
class Outcome:
    event_id: str
    camera: str
    archived: list[str] = field(default_factory=list)
    skipped: str | None = None
    error: str | None = None
    final: bool = False        # el error no se arregla repitiendo
    deferred: bool = False     # falló lo de alrededor, no este vídeo
    bytes: int = 0
    gaps: int = 0
    gap_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while buf := f.read(chunk):
            h.update(buf)
    return h.hexdigest()


class Pipeline:
    def __init__(self, smb: SmbClient, store: dbm.Store, vfilter: VideoFilter,
                 settings: Settings):
        self.smb = smb
        self.store = store
        self.filter = vfilter
        self.s = settings
        # Quien lo monte puede decir si ahora mismo hay algo caído alrededor
        # (share o NAS). Devuelve el motivo, o None si todo responde.
        self.infra_check: Callable[[], str | None] | None = None
        # Lanza si el archivo no está en su disco. Se mira antes de escribir.
        self.archive_check: Callable[[], None] | None = None

    # -- snapshots ---------------------------------------------------------

    def _copy_snapshots(self, ev: Event, out: Outcome) -> None:
        """La imagen del evento, sea cual sea la versión de Frigate.

        Hasta la 0.17 Frigate guardaba un `.jpg` anotado (con la caja dibujada)
        y, con `clean_copy`, un `-clean.webp` sin anotar. Desde la 0.18 el jpg ya
        no existe: el `-clean.webp` es el único snapshot en disco. Se busca primero
        el jpg y, si no está, el webp ocupa su lugar. Sin esto, desde el día de la
        actualización cada evento se archivaba sin imagen, y sin ningún aviso,
        porque que falte un snapshot suelto es normal.
        """
        if self._copy_image(ev, out, ".jpg", kind="snapshot"):
            if self.s.keep_clean_copies:
                self._copy_image(ev, out, "-clean.webp", kind="clean")
        else:
            # Aquí el webp ya es el snapshot: una "copia limpia" sería el mismo
            # fichero dos veces.
            self._copy_image(ev, out, "-clean.webp", kind="snapshot")

    def _copy_image(self, ev: Event, out: Outcome, sufijo: str, *, kind: str) -> bool:
        remoto = f"{self.s.frigate_root}/clips/{ev.camera}-{ev.event_id}{sufijo}"
        rel = archive_path(ev.camera, ev.event_id, ev.label, sufijo)
        destino = os.path.join(self.s.archive_dir, rel)

        if self.s.dry_run:
            out.archived.append(rel)
            return True
        try:
            n = self.smb.download(remoto, destino)
        except SmbUnavailable:
            raise             # el share se cayó a mitad: esto no es «no hay imagen»
        except SmbError as e:
            # Frigate purga los snapshots por su cuenta: que falte uno es
            # normal, no un fallo.
            log.debug("sin imagen %s: %s", remoto, e)
            return False
        self.store.add_file(ev.event_id, kind, rel, ev.start_time,
                            size=n, sha256=sha256_file(destino))
        out.archived.append(rel)
        out.bytes += n
        return True

    # -- vídeo -------------------------------------------------------------

    def _archive_video(self, ev: Event, out: Outcome) -> None:
        start = ev.start_time - self.s.pre_padding
        end = (ev.end_time or ev.start_time) + self.s.post_padding

        plan: Plan = plan_event(self.smb, ev.camera, start, end,
                                frigate_root=self.s.frigate_root)
        out.gaps = len(plan.gaps)
        # Cuántos segundos faltan, no solo en cuántos trozos: que falte un
        # segundo de margen y que falte medio vídeo son cosas muy distintas, y
        # con Frigate recortando su grabación continua lo primero es lo normal.
        out.gap_seconds = sum(b - a for a, b in plan.gaps)
        if not plan.located:
            # Frigate purga recordings por espacio: un evento puede quedarse sin
            # su grabación. Es una ausencia esperable, no un error del sistema.
            out.skipped = SIN_GRABACION
            return

        rel = archive_path(ev.camera, ev.event_id, ev.label, ".mp4")
        destino = os.path.join(self.s.archive_dir, rel)
        if self.s.dry_run:
            out.archived.append(f"{rel} ({plan.describe()})")
            return

        res = assemble(self.smb, plan, destino, precise=self.s.precise)
        # El ensamblado puede haber descartado segmentos rotos.
        out.gaps = len(plan.gaps)
        out.gap_seconds = sum(b - a for a, b in plan.gaps)
        self.store.add_file(ev.event_id, "video", rel, ev.start_time,
                            size=res.size, sha256=sha256_file(destino),
                            gaps=len(plan.gaps), gap_seconds=out.gap_seconds)
        out.archived.append(rel)
        out.bytes += res.size

    # -- entrada principal -------------------------------------------------

    def ready_at(self, ev: Event) -> float:
        """Instante a partir del cual la grabación del evento debería existir."""
        fin_ventana = (ev.end_time or ev.start_time) + self.s.post_padding
        return fin_ventana + self.s.settle_delay

    def register(self, ev: Event, *, source: str = "mqtt") -> None:
        """Lo apunta como pendiente sin procesarlo, para que no se pierda."""
        acepta, motivo = self.filter.decide(
            camera=ev.camera, label=ev.label, start=ev.start_time,
            end=ev.end_time, score=ev.score)
        self.store.add_event(ev.event_id, ev.camera, ev.label, ev.start_time,
                             ev.end_time, selected=acepta, reason=motivo, source=source,
                             has_clip=ev.has_clip)

    def process(self, ev: Event, *, source: str = "mqtt", retry: bool = False) -> Outcome:
        out = Outcome(event_id=ev.event_id, camera=ev.camera)

        if self.store.seen(ev.event_id) and not retry:
            out.skipped = "ya conocido"
            return out

        acepta, motivo = self.filter.decide(
            camera=ev.camera, label=ev.label, start=ev.start_time,
            end=ev.end_time, score=ev.score)

        if not self.s.dry_run:
            self.store.add_event(ev.event_id, ev.camera, ev.label, ev.start_time,
                                 ev.end_time, selected=acepta, reason=motivo, source=source,
                                 has_clip=ev.has_clip)
        previo = self.store.event_error(ev.event_id) if retry and self.store else ""
        try:
            if self.archive_check and not self.s.dry_run:
                self.archive_check()
            if acepta:
                self._archive_video(ev, out)
                if out.skipped == SIN_GRABACION and previo and ev.has_clip:
                    # Que un evento no tenga grabación es normal a la primera.
                    # Pero si ya falló antes, la tuvo: mientras se reintentaba,
                    # Frigate la borró. Eso es un vídeo perdido y hay que decirlo.
                    out.skipped = None
                    ya_no = tr("la grabación ya no está en Frigate; antes: {0}", "")
                    out.error = ya_no + previo.split(ya_no)[-1]
                    out.final = True
            else:
                out.skipped = motivo
            if self.s.keep_snapshots and ev.has_snapshot:
                self._copy_snapshots(ev, out)
        except (AssemblyError, SmbError, OSError) as e:
            out.error = str(e)
            out.final = (isinstance(e, SourceUnusable) and time.time()
                         - (ev.end_time or ev.start_time) > ORIGEN_DEFINITIVO)
        finally:
            if out.error:
                caido = None if out.final else (self.infra_check() if self.infra_check
                                                else None)
                if caido:
                    out.deferred = True
                    log.warning("evento %s aplazado: %s", ev.event_id, caido)
                else:
                    log.error("evento %s: %s", ev.event_id, out.error)
            if not self.s.dry_run:
                if out.deferred:
                    self.store.defer_event(ev.event_id, out.error)
                elif out.error:
                    # Sin marcarlo como hecho: un fallo pasajero no puede costar
                    # el vídeo para siempre.
                    self.store.mark_event_failed(ev.event_id, out.error, final=out.final)
                else:
                    self.store.mark_processed(ev.event_id)
        return out
