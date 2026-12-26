"""Motor de selección: qué eventos merecen que se les guarde el vídeo.

Existe porque la instalación genera entre 8.000 y 9.000 eventos al día, que son
66 horas de vídeo diarias: archivarlo todo cuesta lo mismo que archivar la
grabación continua. Sobre los datos medidos, el único filtro que reduce de
verdad es el de cámara —el 98,4 % del volumen sale de tres cámaras exteriores—,
porque el 98 % de los eventos son `person` y casi todos son `alert`.

Los snapshots no pasan por aquí: son mucho más baratos que el vídeo y conviene
tener el índice visual completo aunque no se guarde el vídeo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .i18n import tr


@dataclass
class VideoFilter:
    """Reglas de selección de vídeo. Vacío significa "no filtrar por ese campo"."""

    cameras: list[str] = field(default_factory=list)
    exclude_cameras: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    min_score: float = 0.0
    min_duration: float = 0.0
    max_duration: float = 0.0            # 0 = sin tope
    hours: list[int] = field(default_factory=list)   # horas locales permitidas
    enabled: bool = True

    def decide(self, *, camera: str, label: str, start: float,
               end: float | None = None, score: float = 1.0) -> tuple[bool, str]:
        """`(se_archiva, motivo)`.

        Devuelve siempre un motivo, tanto si acepta como si descarta: el panel lo
        muestra y sin él no hay forma de entender por qué falta un vídeo.
        """
        if not self.enabled:
            return False, tr("vídeo desactivado")
        if self.exclude_cameras and camera in self.exclude_cameras:
            return False, tr("cámara {0} excluida", camera)
        if self.cameras and camera not in self.cameras:
            return False, tr("cámara {0} no está en la lista", camera)
        if self.labels and label not in self.labels:
            return False, tr("etiqueta {0!r} no está en la lista", label)
        if score < self.min_score:
            return False, tr("score {0:.2f} < {1:.2f}", score, self.min_score)

        if end is not None:
            dur = end - start
            if dur < self.min_duration:
                return False, tr("dura {0:.1f}s, menos del mínimo {1:.0f}s",
                                 dur, self.min_duration)
            if self.max_duration and dur > self.max_duration:
                return False, tr("dura {0:.1f}s, más del máximo {1:.0f}s",
                                 dur, self.max_duration)

        if self.hours:
            h = datetime.fromtimestamp(start).hour
            if h not in self.hours:
                return False, tr("hora {0:02d} fuera de la franja", h)

        return True, tr("acepta")
