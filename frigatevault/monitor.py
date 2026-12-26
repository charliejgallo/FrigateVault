"""Vigilancia de lo que hay alrededor: la carpeta de Frigate y el NAS.

Se pregunta cada minuto en vez de deducirlo de los fallos del archivado, porque
de madrugada pasan horas sin eventos y un NAS caído no se notaría hasta el
primero de la mañana.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections import deque
from typing import Callable

from .i18n import tr

# Una comprobación que no vuelve es una avería: un disco de red colgado no da
# error, simplemente no contesta.
STALLED = 120.0


class Probe:
    """Una comprobación, y desde cuándo falla."""

    def __init__(self, check: Callable[[], None]):
        self._check = check
        self._lock = threading.Lock()
        self._empezada: float | None = None
        self.down_since: float | None = None
        self.error = ""

    def run(self) -> bool:
        inicio = time.time()
        with self._lock:
            self._empezada = self._empezada or inicio
        try:
            self._check()
        except Exception as e:  # noqa: BLE001 - fallar es la respuesta
            with self._lock:
                self.down_since = self.down_since or inicio
                self.error = str(e)[:200]
                self._empezada = None
            return False
        with self._lock:
            self.down_since, self.error, self._empezada = None, "", None
        return True

    def as_dict(self, *, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._lock:
            desde, error = self.down_since, self.error
            if desde is None and self._empezada and now - self._empezada > STALLED:
                desde, error = self._empezada, tr("no contesta")
        return {"ok": desde is None, "down_since": desde, "error": error}


def check_archive(path: str) -> None:
    """Escribe y borra un fichero: que el directorio exista no prueba nada si el
    disco se ha remontado en solo lectura."""
    if not os.path.isdir(path):
        raise OSError(tr("no existe {0}", path))
    prueba = os.path.join(path, f".frigatevault-{os.getpid()}-{threading.get_ident()}.part")
    try:
        with open(prueba, "wb") as f:
            f.write(b"ok")
            f.flush()
            os.fsync(f.fileno())
    finally:
        if os.path.exists(prueba):
            os.unlink(prueba)


def disk(path: str) -> dict:
    try:
        d = shutil.disk_usage(path)
    except OSError:
        return {}
    return {"free": d.free, "total": d.total}


class QueueGrowth:
    """¿Lleva una hora creciendo la cola?

    Una hora y no menos: a primera hora de la mañana entran eventos a rachas y la
    cola sube y baja sin que pase nada.
    """

    WINDOW = 3600.0

    def __init__(self) -> None:
        self._muestras: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()       # la alimentan el ciclo y el panel

    def add(self, pending: int, *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._muestras.append((now, pending))
            # Se conserva una muestra anterior a la ventana: es la de referencia.
            while len(self._muestras) > 2 and now - self._muestras[1][0] >= self.WINDOW:
                self._muestras.popleft()

    def as_dict(self) -> dict:
        with self._lock:
            if len(self._muestras) < 2:
                return {"growing": False}
            (t0, antes), (t1, ahora) = self._muestras[0], self._muestras[-1]
        if t1 - t0 < self.WINDOW:
            return {"growing": False}
        return {"growing": ahora > antes, "before": antes}
