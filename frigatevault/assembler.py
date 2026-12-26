"""Ensamblado del vídeo de un evento a partir de los segmentos de Frigate.

Frigate ya no guarda un MP4 por evento: `clips/` solo tiene snapshots, y el vídeo
se recorta de `recordings/` bajo demanda. Como su API no es alcanzable desde la
red, lo recortamos nosotros, que además nos deja elegir el padding.

El coste es acotado: se leen solo los segundos del evento, no las horas de
grabación que los rodean.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import timezone

from .paths import Segment, coverage_gaps, hour_dir, hours_spanned, segments_in_hour, select_segments
from .i18n import tr
from .smb import SmbClient

log = logging.getLogger(__name__)


class AssemblyError(RuntimeError):
    pass


class SourceUnusable(AssemblyError):
    """Frigate tiene los segmentos, pero ninguno se puede leer."""


@dataclass
class Located:
    """Un segmento situado y con su ruta en el share."""

    segment: Segment
    remote: str


@dataclass
class Plan:
    """Lo que haría falta para ensamblar un evento. No toca nada."""

    camera: str
    start: float
    end: float
    located: list[Located] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)

    @property
    def bytes_to_read(self) -> int:
        return 0  # se rellena tras consultar tamaños, si hace falta

    @property
    def covered(self) -> float:
        return (self.end - self.start) - sum(b - a for a, b in self.gaps)

    @property
    def complete(self) -> bool:
        return not self.gaps

    def describe(self) -> str:
        total = self.end - self.start
        pct = 100.0 * self.covered / total if total else 0.0
        s = f"{self.camera}: {len(self.located)} segmentos, {self.covered:.1f}/{total:.1f}s ({pct:.0f}%)"
        if self.gaps:
            s += f", {len(self.gaps)} hueco(s)"
        return s


@dataclass
class Result:
    path: str
    size: int
    duration: float
    plan: Plan


def plan_event(smb: SmbClient, camera: str, start: float, end: float, *,
               frigate_root: str = "frigate", segment_seconds: float = 10.0) -> Plan:
    """Localiza los segmentos que cubren `[start, end]`. Solo lee listados.

    La ventana se recorre por horas **UTC**: es el formato en que Frigate nombra
    los directorios de `recordings/`, y usar hora local apuntaría a otro momento
    del día sin que saltara ningún error.
    """
    if end <= start:
        raise ValueError("ventana vacía o invertida")

    located: list[Located] = []
    todos: list[Segment] = []

    for hora in hours_spanned(start, end):
        rel = hour_dir(camera, hora)
        remoto = f"{frigate_root}/recordings/{rel}"
        nombres = smb.listdir(remoto, missing_ok=True)
        if not nombres:
            log.debug("sin grabación en %s", remoto)
            continue
        segs = segments_in_hour(nombres, hora, segment_seconds=segment_seconds)
        for s in select_segments(segs, start, end):
            located.append(Located(segment=s, remote=f"{remoto}/{s.name}"))
        todos.extend(segs)

    located.sort(key=lambda l: l.segment.start)
    return Plan(camera=camera, start=start, end=end,
                located=located, gaps=coverage_gaps(todos, start, end))


def _ffmpeg(args: list[str]) -> str:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssemblyError(tr("ffmpeg falló ({0}): {1}",
                               proc.returncode, proc.stderr.strip()[:500]))
    return proc.stderr


def probe_duration(path: str) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True)
    try:
        return float(proc.stdout.strip())
    except ValueError:
        raise AssemblyError(tr("ffprobe no devolvió duración para {0}: {1}",
                               path, proc.stderr.strip()[:200]))


def _sanos(locales: list[tuple[Located, str]], *, a_fondo: bool) -> list[tuple[Located, str]]:
    """Los segmentos que sirven.

    Cuando Frigate se apaga de golpe deja a medias el que estaba escribiendo:
    vacío, o sin el índice que ffmpeg necesita. Uno solo hace fallar la unión
    entera, y así se perdió un vídeo que tenía bien todo lo demás.

    Mirar el tamaño no cuesta nada y se hace siempre. `a_fondo` abre cada uno con
    ffprobe; se deja para cuando la unión ya ha fallado, porque hacerlo en los
    miles de eventos diarios que van bien sería pagar por nada.
    """
    out = []
    for loc, p in locales:
        if os.path.getsize(p) == 0:
            continue
        if a_fondo:
            try:
                probe_duration(p)
            except AssemblyError:
                continue
        out.append((loc, p))
    return out


def assemble(smb: SmbClient, plan: Plan, out_path: str, *,
             precise: bool = False, allow_gaps: bool = True,
             workdir: str | None = None) -> Result:
    """Descarga los segmentos del plan y produce un único MP4.

    Sin recodificar (`-c copy`): la CPU de una Zimaboard no está para transcodificar
    y no hace falta, porque solo estamos recortando.

    `precise=False` (por defecto) incluye los segmentos completos que solapan la
    ventana. Sobran unos segundos por cada extremo, pero no hay artefactos y es lo
    que el padding absorbe. `precise=True` recorta al segundo, aunque con `-c copy`
    el corte cae igualmente en el keyframe más cercano.
    """
    if not plan.located:
        raise AssemblyError(tr("no hay grabación para {0} en la ventana pedida", plan.camera))
    if plan.gaps and not allow_gaps:
        raise AssemblyError(tr("grabación incompleta: {0} hueco(s)", len(plan.gaps)))

    tmp = workdir or tempfile.mkdtemp(prefix="fvault-")
    creado = workdir is None
    try:
        locales = []
        for i, loc in enumerate(plan.located):
            destino = os.path.join(tmp, f"{i:04d}.mp4")
            smb.download(loc.remote, destino)
            locales.append((loc, destino))

        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        parcial = f"{out_path}.part"

        def unir(piezas: list[tuple[Located, str]]) -> None:
            lista = os.path.join(tmp, "concat.txt")
            with open(lista, "w") as f:
                for _, p in piezas:
                    # El concat demuxer parte la línea en comillas simples.
                    f.write(f"file '{p}'\n")
            args = ["-f", "concat", "-safe", "0", "-i", lista]
            if precise:
                offset = max(0.0, plan.start - piezas[0][0].segment.start)
                args += ["-ss", f"{offset:.3f}", "-t", f"{plan.end - plan.start:.3f}"]
            # `-f mp4` explícito: la salida es un `.part` y ffmpeg no puede deducir
            # el contenedor por la extensión.
            args += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", parcial]
            # Si la pieza que no se abre no es la primera, ffmpeg la salta y sale
            # con éxito: quedaría un vídeo recortado con aspecto de completo.
            if "Impossible to open" in (err := _ffmpeg(args)):
                raise AssemblyError(tr("ffmpeg se saltó un segmento: {0}", err.strip()[:300]))

        inservible = (tr("los {0} segmento(s) que guarda Frigate están vacíos o dañados",
                         len(locales)))
        buenos = _sanos(locales, a_fondo=False)
        if not buenos:
            raise SourceUnusable(inservible)
        try:
            unir(buenos)
        except AssemblyError:
            enteros = _sanos(buenos, a_fondo=True)
            if not enteros:
                raise SourceUnusable(inservible) from None
            if len(enteros) == len(buenos):
                raise                 # los segmentos están bien: el fallo es otro
            buenos = enteros
            unir(buenos)
        if len(buenos) < len(locales):
            log.warning("%s: %d de %d segmentos inservibles; se guarda el resto",
                        os.path.basename(out_path), len(locales) - len(buenos), len(locales))
            # El hueco se declara: un vídeo incompleto que se da por completo
            # engaña más que uno que falta.
            plan.located = [loc for loc, _ in buenos]
            plan.gaps = coverage_gaps([l.segment for l in plan.located], plan.start, plan.end)

        size = os.path.getsize(parcial)
        if size == 0:
            os.unlink(parcial)
            raise AssemblyError(tr("ffmpeg produjo un fichero vacío"))
        dur = probe_duration(parcial)
        # Rename atómico: un corte a mitad no deja un MP4 truncado con aspecto
        # de válido, que es lo peor que puede pasarle a un archivo de vídeo.
        os.replace(parcial, out_path)
        return Result(path=out_path, size=size, duration=dur, plan=plan)
    finally:
        if creado:
            shutil.rmtree(tmp, ignore_errors=True)
