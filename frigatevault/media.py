"""Servir el archivo: vídeo, imagen y miniaturas.

Un endpoint que acepte una ruta es una puerta para leer cualquier cosa del
contenedor, así que aquí **no se sirve nunca una ruta que venga de fuera**: se
recibe un id, se busca en la base de datos, se resuelve, y se comprueba que cae
dentro del archivo antes de abrir nada. Es la misma verificación que hace el
purgador, y por el mismo motivo.

Las miniaturas se generan la primera vez que alguien las pide y se guardan: los
snapshots miden 630 KB de media, así que una cuadrícula de cuarenta serían 25 MB
si se sirvieran tal cual.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

from .i18n import tr

log = logging.getLogger(__name__)

THUMB_WIDTH = 360
THUMB_QUALITY = 6          # escala de ffmpeg: 2 es casi sin pérdida, 31 pésimo

# `nice` si el sistema lo tiene; si no, se lanza sin prioridad rebajada.
NICE = ["nice", "-n", "15"] if os.path.exists("/usr/bin/nice") else []


class NotFound(Exception):
    pass


class Unsafe(Exception):
    """La ruta registrada apunta fuera del archivo."""


def resolve(store, file_id: int, archive_dir: str) -> tuple[str, dict]:
    """`(ruta_absoluta, fila)` de un fichero registrado."""
    with store._lock:
        r = store.conn.execute(
            "SELECT f.id, f.event_id, f.kind, f.rel_path, f.size, f.event_time,"
            "       f.gaps, f.gap_seconds, f.nas_state,"
            "       e.camera, e.label, e.start_time, e.end_time"
            "  FROM files f JOIN events e ON e.event_id = f.event_id"
            " WHERE f.id = ?", (file_id,)).fetchone()
    if r is None:
        raise NotFound(tr("no existe el fichero {0}", file_id))

    raiz = os.path.realpath(archive_dir)
    full = os.path.realpath(os.path.join(raiz, r["rel_path"]))
    if full != raiz and not full.startswith(raiz + os.sep):
        raise Unsafe(tr("{0!r} queda fuera del archivo", r['rel_path']))
    if not os.path.exists(full):
        raise NotFound(tr("{0} ya no está en disco", r['rel_path']))
    return full, dict(r)


def download_name(fila: dict) -> str:
    """Nombre para descargar que se entienda fuera de aquí.

    `Timbre 2026-09-10 09-15-32 person.mp4` en vez del id interno, que no le
    dice nada a nadie cuando el fichero acaba en la carpeta de descargas.
    """
    ext = os.path.splitext(fila["rel_path"])[1] or ".mp4"
    cuando = time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(fila["start_time"]))
    etiqueta = f" {fila['label']}" if fila.get("label") else ""
    return f"{fila['camera']} {cuando}{etiqueta}{ext}"


class ThumbCache:
    """Miniaturas generadas a demanda, con tope de espacio.

    Se generan bajo demanda porque la mayoría de los eventos no se miran nunca:
    hacerlas todas al archivar costaría espacio y tiempo por cada uno de los
    nueve mil eventos diarios, para que se vean unas pocas.
    """

    def __init__(self, cache_dir: str, *, max_bytes: int = 512 * 1024 ** 2,
                 width: int = THUMB_WIDTH, workers: int = 2):
        self.dir = cache_dir
        self.max_bytes = max_bytes
        self.width = width
        self._lock = threading.Lock()
        # Una galería pide sesenta miniaturas de golpe. Sin límite, eso son
        # sesenta ffmpeg a la vez peleándose con el archivado por la CPU —medido:
        # con la cola de archivado llena, una miniatura pasa de milisegundos a
        # más de cinco segundos—. Con dos en paralelo se generan igual de rápido
        # en total y el archivado no se entera.
        self._slots = threading.Semaphore(workers)
        os.makedirs(self.dir, exist_ok=True)

    def path_for(self, file_id: int) -> str:
        # En subcarpetas de cien: un directorio con cientos de miles de ficheros
        # es lento de listar en cualquier sistema de ficheros.
        return os.path.join(self.dir, str(file_id // 100), f"{file_id}.jpg")

    def get(self, file_id: int, source: str) -> str:
        """Devuelve la miniatura, generándola si hace falta."""
        destino = self.path_for(file_id)
        if os.path.exists(destino) and os.path.getmtime(destino) >= os.path.getmtime(source):
            return destino
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        with self._slots:
            # Otro hilo pudo generarla mientras esperábamos el turno.
            if os.path.exists(destino):
                return destino
            self._generate(source, destino)
        return destino

    def _generate(self, source: str, destino: str) -> None:
        tmp = f"{destino}.part"
        es_video = source.lower().endswith((".mp4", ".mkv", ".mov"))
        # Prioridad baja: mirar el archivo nunca debe retrasar llenarlo.
        args = [*NICE, "ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        if es_video:
            # Un fotograma pasado el primer segundo: el primero suele ser el más
            # oscuro o el que aún no ha entrado en foco.
            args += ["-ss", "1"]
        args += ["-i", source, "-frames:v", "1",
                 "-vf", f"scale={self.width}:-2",
                 "-q:v", str(THUMB_QUALITY), "-f", "image2", tmp]
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode != 0 or not os.path.exists(tmp):
            if es_video:
                # Un clip de menos de un segundo no tiene fotograma en el
                # segundo 1; se reintenta desde el principio.
                proc = subprocess.run(
                    [*NICE, "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", source,
                     "-frames:v", "1", "-vf", f"scale={self.width}:-2",
                     "-q:v", str(THUMB_QUALITY), "-f", "image2", tmp],
                    capture_output=True, text=True)
            if proc.returncode != 0 or not os.path.exists(tmp):
                raise NotFound(tr("no se pudo hacer la miniatura: {0}", proc.stderr[:200]))
        os.replace(tmp, destino)

    # -- mantenimiento -----------------------------------------------------

    def stats(self) -> dict:
        n = total = 0
        for root, _, files in os.walk(self.dir):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                    n += 1
                except OSError:
                    pass
        return {"files": n, "bytes": total, "max_bytes": self.max_bytes}

    def prune(self) -> int:
        """Tira las menos usadas hasta bajar del tope. Devuelve cuántas quitó."""
        with self._lock:
            entradas = []
            for root, _, files in os.walk(self.dir):
                for f in files:
                    p = os.path.join(root, f)
                    try:
                        st = os.stat(p)
                        entradas.append((st.st_atime, st.st_size, p))
                    except OSError:
                        pass
            total = sum(e[1] for e in entradas)
            if total <= self.max_bytes:
                return 0
            entradas.sort()          # por último acceso: primero las olvidadas
            quitadas = 0
            objetivo = int(self.max_bytes * 0.9)
            for _, size, p in entradas:
                if total <= objetivo:
                    break
                try:
                    os.remove(p)
                    total -= size
                    quitadas += 1
                except OSError:
                    pass
            return quitadas
