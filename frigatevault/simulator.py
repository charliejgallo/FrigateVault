"""Simulador: cuánto costaría archivar con unos filtros dados.

Es la pieza que hace útil al panel. Sin ella, elegir filtros y retención es
adivinar: se descubre lo que costaba cuando el disco se llena.

Estima a partir de **nuestros propios datos**, no de `frigate.db` (que sobre SMB
solo admite consultas cortas). Se registra *todo* evento que llega, pase o no el
filtro, así que el histórico sirve para responder «¿y si además guardara las
exteriores?» aunque ahora mismo estén excluidas.

Los tamaños salen de lo ya archivado: bytes por segundo de vídeo de cada cámara,
que varían bastante entre ellas (bitrates distintos), y peso medio de snapshot.
Mientras no haya nada archivado se usan los valores medidos en la instalación de
referencia, y se avisa de que son estimaciones a ciegas.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .db import Store
from .filters import VideoFilter

# Medidos en la instalación real: ~230 KB/s de vídeo y snapshots de 628 KB (jpg)
# y 346 KB (webp). Solo se usan mientras no haya datos propios.
FALLBACK_VIDEO_BPS = 230_000.0
FALLBACK_SNAPSHOT_BYTES = 628_000.0
FALLBACK_CLEAN_BYTES = 346_000.0

DIA = 86400.0


@dataclass
class Estimate:
    days_observed: float = 0.0
    events_per_day: float = 0.0
    selected_per_day: float = 0.0
    video_bytes_per_day: float = 0.0
    snapshot_bytes_per_day: float = 0.0
    by_camera: dict = field(default_factory=dict)
    measured: bool = False        # ¿los tamaños salen de datos propios?
    sample_events: int = 0

    @property
    def total_bytes_per_day(self) -> float:
        return self.video_bytes_per_day + self.snapshot_bytes_per_day

    def days_until(self, quota_bytes: int, used_bytes: int = 0) -> float:
        libre = max(0, quota_bytes - used_bytes)
        return libre / self.total_bytes_per_day if self.total_bytes_per_day > 0 else float("inf")


class Simulator:
    def __init__(self, store: Store, *, pre_padding: float = 5.0,
                 post_padding: float = 5.0, segment_seconds: float = 10.0):
        self.store = store
        self.pre = pre_padding
        self.post = post_padding
        self.segment = segment_seconds

    # -- calibración -------------------------------------------------------

    def video_bps(self) -> tuple[dict[str, float], bool]:
        """Bytes por segundo de vídeo, por cámara. `(tabla, hay_medidas)`.

        Se calcula sobre el vídeo ya archivado. Las cámaras difieren bastante
        —se han visto de 4,4 MiB y de 10,4 MiB para eventos parecidos— así que
        una media global repartiría mal el coste entre ellas.
        """
        pad = self.pre + self.post
        seg = self.segment
        with self.store._lock:
            filas = self.store.conn.execute(
                # Los segundos que de verdad ocupa cada vídeo: la duración del
                # evento más su padding, redondeada hacia arriba al segmento
                # completo, y sumada **evento a evento**.
                "SELECT e.camera camera, SUM(f.size) bytes, COUNT(*) n,"
                "       SUM(CAST((MAX(e.end_time - e.start_time, 0) + ? + ? - 1)"
                "                / ? AS INTEGER) * ?) segs"
                "  FROM files f JOIN events e ON e.event_id = f.event_id"
                " WHERE f.kind='video' AND f.size IS NOT NULL AND e.end_time IS NOT NULL"
                " GROUP BY e.camera", (pad, seg, seg, seg)).fetchall()
        tabla, medido = {}, False
        for r in filas:
            # Antes se sumaba el padding UNA vez para toda la cámara en lugar de
            # una por evento. Con miles de eventos el divisor quedaba minúsculo y
            # el bitrate salía inflado en más de un 60 %: el simulador predecía
            # 111 GiB/día donde la ocupación real medida eran 67.
            segs = (r["segs"] or 0) + 0.0
            if segs > 1 and r["bytes"]:
                tabla[r["camera"]] = r["bytes"] / segs
                medido = True
        return tabla, medido

    def snapshot_bytes(self) -> tuple[float, float]:
        with self.store._lock:
            r = self.store.conn.execute(
                "SELECT kind, AVG(size) media FROM files"
                " WHERE size IS NOT NULL AND kind IN ('snapshot','clean') GROUP BY kind"
            ).fetchall()
        d = {row["kind"]: row["media"] for row in r}
        return (d.get("snapshot") or FALLBACK_SNAPSHOT_BYTES,
                d.get("clean") or FALLBACK_CLEAN_BYTES)

    # -- estimación --------------------------------------------------------

    def estimate(self, vf: VideoFilter, *, window_days: float = 7.0,
                 keep_snapshots: bool = True, keep_clean: bool = False,
                 now: float | None = None) -> Estimate:
        """Coste diario si se aplicaran estos filtros al histórico observado."""
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        desde = now - window_days * DIA

        with self.store._lock:
            eventos = self.store.conn.execute(
                "SELECT camera, label, start_time, end_time FROM events"
                " WHERE start_time >= ? ORDER BY start_time", (desde,)).fetchall()

        est = Estimate(sample_events=len(eventos))
        if not eventos:
            return est

        primero, ultimo = eventos[0]["start_time"], eventos[-1]["start_time"]
        # Con pocas horas de datos, extrapolar a un día miente menos si se dice
        # cuántos días se han observado de verdad.
        est.days_observed = max((ultimo - primero) / DIA, 1e-6)

        bps, medido = self.video_bps()
        est.measured = medido
        snap_b, clean_b = self.snapshot_bytes()

        vistos = 0
        for e in eventos:
            vistos += 1
            cam = e["camera"]
            por_cam = est.by_camera.setdefault(
                cam, {"events": 0, "selected": 0, "video_bytes": 0.0, "snapshot_bytes": 0.0})
            por_cam["events"] += 1

            if keep_snapshots:
                b = snap_b + (clean_b if keep_clean else 0.0)
                est.snapshot_bytes_per_day += b
                por_cam["snapshot_bytes"] += b

            acepta, _ = vf.decide(camera=cam, label=e["label"] or "",
                                  start=e["start_time"], end=e["end_time"])
            if not acepta:
                continue
            por_cam["selected"] += 1

            dur = (e["end_time"] or e["start_time"]) - e["start_time"]
            # Misma cuenta que en la calibración: duración + padding, redondeado
            # hacia arriba al segmento. Si las dos no coinciden, el simulador
            # predice una cosa y el archivo acaba ocupando otra.
            import math
            ventana = math.ceil((dur + self.pre + self.post) / self.segment) * self.segment
            b = ventana * bps.get(cam, FALLBACK_VIDEO_BPS)
            est.video_bytes_per_day += b
            por_cam["video_bytes"] += b

        # Todo lo acumulado es del periodo observado: pasarlo a diario.
        f = 1.0 / est.days_observed
        est.events_per_day = vistos * f
        est.selected_per_day = sum(c["selected"] for c in est.by_camera.values()) * f
        est.video_bytes_per_day *= f
        est.snapshot_bytes_per_day *= f
        for c in est.by_camera.values():
            c["video_bytes"] *= f
            c["snapshot_bytes"] *= f
            c["events_per_day"] = c["events"] * f
            c["selected_per_day"] = c["selected"] * f
        return est
