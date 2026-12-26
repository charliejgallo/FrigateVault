"""Rutas de Frigate: epochs, ventanas UTC y selección de segmentos.

El módulo más delicado del proyecto. Las rutas de `recordings/` que escribe Frigate
están en **UTC**, no en hora local: verificado sobre la instalación real, donde
`recordings/2026-09-09/00/Timbre/03.41.mp4` se escribió a las 21:03 hora local
(UTC-3). Calcular la ventana en hora local extraería vídeo de tres horas antes,
y el fallo pasaría desapercibido mucho tiempo.

Todo lo de aquí es puro: no toca red ni disco, para poder probarlo aislado.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# Duración de segmento que se supone cuando no hay suficientes para medirla.
# Ojo: es solo un respaldo. En la instalación real las cámaras interiores
# alternan segmentos de 8 y 12 s, así que dar 10 por hecho recortaba los de 12 e
# inventaba un hueco de 2 s en cada uno.
SEGMENT_SECONDS = 10

# Cuánto puede estirarse un segmento sobre la duración típica antes de que lo que
# hay en medio se considere un hueco de grabación y no un segmento largo.
GAP_FACTOR = 1.5

_EVENT_ID = re.compile(r"^(\d+\.?\d*)-([0-9a-z]+)$")
_SEGMENT_NAME = re.compile(r"^(\d{2})\.(\d{2})\.mp4$")
# <camara>-<id>[-clean].<ext>
_SNAPSHOT_NAME = re.compile(r"^(?P<cam>.+?)-(?P<id>\d+\.?\d*-[0-9a-z]+?)(?P<clean>-clean)?\.(?P<ext>jpg|webp|png)$")


def event_epoch(event_id: str) -> float:
    """Epoch de inicio a partir del id de Frigate (`1788983392.10518-a1errs`).

    Es la hora real del suceso, y por eso la retención se cuenta desde aquí y no
    desde la fecha de copia: si no, un backfill haría "nacer" hoy a quince días
    de eventos y morirían todos el mismo día.
    """
    m = _EVENT_ID.match(event_id)
    if not m:
        raise ValueError(f"id de evento no reconocido: {event_id!r}")
    return float(m.group(1))


def parse_snapshot_name(name: str) -> tuple[str, str, bool, str] | None:
    """`(camara, event_id, es_clean, extension)` de un fichero de `clips/`."""
    m = _SNAPSHOT_NAME.match(name)
    if not m:
        return None
    return m["cam"], m["id"], bool(m["clean"]), m["ext"]


def hour_dir(camera: str, when: datetime) -> str:
    """Directorio de una hora concreta, relativo a `recordings/`.

    `when` debe venir en UTC. Se exige tz explícita: un datetime ingenuo aquí es
    justo el bug que este módulo existe para evitar.
    """
    if when.tzinfo is None:
        raise ValueError("hour_dir exige un datetime con tz (UTC)")
    u = when.astimezone(timezone.utc)
    return f"{u:%Y-%m-%d}/{u:%H}/{camera}"


def hours_spanned(start: float, end: float) -> list[datetime]:
    """Horas UTC que toca la ventana `[start, end]`, inclusive.

    Una ventana puede cruzar el cambio de hora y el de día; ambos casos salen de
    aquí resueltos.
    """
    if end < start:
        raise ValueError("ventana invertida: end < start")
    first = datetime.fromtimestamp(start, timezone.utc).replace(minute=0, second=0, microsecond=0)
    last = datetime.fromtimestamp(end, timezone.utc).replace(minute=0, second=0, microsecond=0)
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur += timedelta(hours=1)
    return out


@dataclass(frozen=True)
class Segment:
    """Un segmento de grabación ya situado en el tiempo."""

    name: str          # "03.41.mp4"
    hour: datetime     # inicio de su hora, en UTC
    start: float       # epoch de inicio
    end: float         # epoch de fin (inicio del siguiente, o +SEGMENT_SECONDS)

    @property
    def duration(self) -> float:
        return self.end - self.start


def segments_in_hour(names: list[str], hour: datetime, segment_seconds: float = SEGMENT_SECONDS) -> list[Segment]:
    """Sitúa en el tiempo los ficheros listados de un directorio de hora.

    Los nombres son `MM.SS.mp4` y no caen en múltiplos exactos de 10 s (la
    instalación real va en `03.41`, `03.51`, `04.01`…), así que hay que listar el
    directorio: no se pueden adivinar.
    """
    if hour.tzinfo is None:
        raise ValueError("segments_in_hour exige un datetime con tz (UTC)")
    hour = hour.astimezone(timezone.utc)
    base = hour.timestamp()

    found = []
    for n in names:
        m = _SEGMENT_NAME.match(n)
        if m:
            mm, ss = int(m.group(1)), int(m.group(2))
            found.append((base + mm * 60 + ss, n))
    found.sort()

    # La duración típica se mide sobre los propios datos en vez de darla por
    # supuesta: cada cámara puede tener la suya, y en la instalación real las
    # interiores alternan 8 y 12 s. La mediana ignora los saltos grandes, que son
    # precisamente los huecos que queremos detectar.
    tipica = segment_seconds
    if len(found) >= 4:
        difs = [b[0] - a[0] for a, b in zip(found, found[1:])]
        cortas = [d for d in difs if d <= segment_seconds * 3]
        if len(cortas) >= 3:
            tipica = statistics.median(cortas)
    limite = tipica * GAP_FACTOR

    segs = []
    for i, (start, name) in enumerate(found):
        nxt = found[i + 1][0] if i + 1 < len(found) else start + tipica
        hueco = nxt - start
        # Un salto muy por encima de lo típico es grabación que falta, no un
        # segmento largo: preferimos declarar un hueco de más que dar por
        # cubierto un tramo que nadie grabó.
        end = nxt if hueco <= limite else start + tipica
        segs.append(Segment(name=name, hour=hour, start=start, end=end))
    return segs


def select_segments(segs: list[Segment], start: float, end: float) -> list[Segment]:
    """Segmentos que solapan la ventana `[start, end]`.

    Solape estricto: un segmento que solo toca el borde no entra.
    """
    return [s for s in segs if s.start < end and s.end > start]


def coverage_gaps(segs: list[Segment], start: float, end: float) -> list[tuple[float, float]]:
    """Tramos de la ventana sin grabación disponible.

    Frigate purga por espacio, así que un evento reciente puede tener ya sus
    segmentos borrados. Un archivador que no lo detecte produce vídeos mudos y
    los da por buenos.
    """
    sel = select_segments(segs, start, end)
    gaps, cursor = [], start
    for s in sorted(sel, key=lambda x: x.start):
        if s.start > cursor:
            gaps.append((cursor, s.start))
        cursor = max(cursor, s.end)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def archive_path(camera: str, event_id: str, label: str, suffix: str, tz: timezone | None = None) -> str:
    """Ruta de destino, relativa a la raíz del archivo.

    Al contrario que `recordings/`, esta se escribe en **hora local**: la mira un
    humano buscando "lo que pasó el martes por la tarde", no una máquina.
    """
    ep = event_epoch(event_id)
    dt = datetime.fromtimestamp(ep, tz) if tz else datetime.fromtimestamp(ep)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", label or "sin_etiqueta")
    return f"{camera}/{dt:%Y}/{dt:%m}/{dt:%d}/{dt:%H%M%S}-{safe}-{event_id}{suffix}"
