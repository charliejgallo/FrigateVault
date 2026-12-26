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
            return False, "vídeo desactivado"
        if self.exclude_cameras and camera in self.exclude_cameras:
            return False, f"cámara {camera} excluida"
        if self.cameras and camera not in self.cameras:
            return False, f"cámara {camera} no está en la lista"
        if self.labels and label not in self.labels:
            return False, f"etiqueta {label!r} no está en la lista"
        if score < self.min_score:
            return False, f"score {score:.2f} < {self.min_score:.2f}"

        if end is not None:
            dur = end - start
            if dur < self.min_duration:
                return False, f"dura {dur:.1f}s, menos del mínimo {self.min_duration:.0f}s"
            if self.max_duration and dur > self.max_duration:
                return False, f"dura {dur:.1f}s, más del máximo {self.max_duration:.0f}s"

        if self.hours:
            h = datetime.fromtimestamp(start).hour
            if h not in self.hours:
                return False, f"hora {h:02d} fuera de la franja"

        return True, "acepta"
