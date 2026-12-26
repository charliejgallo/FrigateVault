"""Recuperar lo que Frigate tiene y aquí falta.

Lo que ocurre con el NAS apagado, o en los segundos que dura un reinicio, no llega
nunca: MQTT no lo repite. Se compara lo que Frigate conserva con lo que consta aquí
y lo que falte se apunta como pendiente. De traerlo se encarga el mismo barrido que
recoge lo que dejó a medias un reinicio, detrás de lo nuevo.

Se compara por identificador y no por fechas, así que da igual saber cuándo se
estuvo parado: mirar un periodo entero no duplica nada.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from dataclasses import dataclass, field

from .db import Store
from .frigate_db import FrigateDb
from .mqtt import Event
from .pipeline import Pipeline
from .simulator import FALLBACK_VIDEO_BPS, Simulator

log = logging.getLogger(__name__)

DIA = 86400.0

# Lo recién terminado puede estar todavía llegando por MQTT o en la cola.
RECIENTE = 600.0

# Menos que esto sin escuchar es una reconexión: no merece un aviso.
PARADA_MINIMA = 120.0


class StalePlan(RuntimeError):
    """Se pidió recuperar algo distinto de lo último que se enseñó."""


@dataclass
class Plan:
    id: int
    since: float
    until: float
    found: int = 0                      # cuántos tiene Frigate en el periodo
    events: list[Event] = field(default_factory=list)       # los que faltan
    bytes: float = 0.0
    by_camera: dict[str, dict] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"id": self.id, "since": self.since, "until": self.until,
                "found": self.found, "missing": len(self.events), "bytes": self.bytes,
                "with_video": sum(c["with_video"] for c in self.by_camera.values()),
                "by_camera": [{"camera": k, **v} for k, v in
                              sorted(self.by_camera.items(), key=lambda x: -x[1]["events"])]}


class Recovery:
    CLAVE_VIVO = "listening_at"
    CLAVE_PARADA = "last_gap"
    CLAVE_ULTIMA = "last_recovery"

    def __init__(self, store: Store, pipeline: Pipeline, frigate: FrigateDb):
        self.store, self.pipeline, self.frigate = store, pipeline, frigate
        self._lock = threading.Lock()
        self._plan: Plan | None = None

    # -- cuándo se dejó de escuchar ----------------------------------------

    def heartbeat(self, *, now: float | None = None) -> None:
        """«Ahora mismo se está escuchando». El hueco entre dos es una parada."""
        now = time.time() if now is None else now
        antes = float(self.store.get_state(self.CLAVE_VIVO) or 0)
        if antes and now - antes > PARADA_MINIMA:
            # Si la parada anterior sigue sin recuperar, se amplía.
            previa = self.gap()
            desde = min(antes, previa["from"]) if previa else antes
            self.store.set_state(self.CLAVE_PARADA, json.dumps({"from": desde, "to": now}))
            log.info("sin escuchar a Frigate durante %.0f min", (now - antes) / 60)
        self.store.set_state(self.CLAVE_VIVO, str(now))

    def gap(self) -> dict | None:
        return json.loads(self.store.get_state(self.CLAVE_PARADA) or "null")

    # -- mirar y recuperar -------------------------------------------------

    def scan(self, *, days: float = 0.0, since_gap: bool = False, retention_days: int,
             inflight: set[str] = frozenset(), now: float | None = None) -> Plan:
        """Qué falta. No cambia nada. `days` 0 es todo lo que Frigate conserve."""
        now = time.time() if now is None else now
        # Más viejo que la retención se borraría en la siguiente purga.
        desde = now - (min(days, retention_days) if days else retention_days) * DIA
        parada = self.gap()
        if since_gap and parada:
            # Un evento largo pudo empezar antes de la parada y acabar en ella.
            desde = max(now - retention_days * DIA, parada["from"] - 3600)
        plan = Plan(id=int(now * 1000), since=desde, until=now - RECIENTE)
        eventos = self.frigate.events(plan.since, plan.until)
        plan.found = len(eventos)
        sabidos = self.store.known_events(plan.since - 60, plan.until + 60)
        plan.events = [e for e in eventos if e.event_id not in sabidos
                       and e.event_id not in inflight and e.end_time < plan.until]
        self._estimar(plan)
        with self._lock:
            self._plan = plan
        return plan

    def _estimar(self, plan: Plan) -> None:
        if not plan.events:
            return
        s = self.pipeline.s
        sim = Simulator(self.store, pre_padding=s.pre_padding, post_padding=s.post_padding)
        bps, _ = sim.video_bps()
        imagen = sim.snapshot_bytes()[0]
        for e in plan.events:
            acepta, _ = self.pipeline.filter.decide(
                camera=e.camera, label=e.label, start=e.start_time, end=e.end_time,
                score=e.score)
            c = plan.by_camera.setdefault(e.camera, {"events": 0, "with_video": 0, "bytes": 0.0})
            c["events"] += 1
            if acepta and e.has_clip:
                dur = max(0.0, e.end_time - e.start_time) + s.pre_padding + s.post_padding
                c["with_video"] += 1
                c["bytes"] += (math.ceil(dur / sim.segment) * sim.segment
                               * bps.get(e.camera, FALLBACK_VIDEO_BPS))
            if e.has_snapshot and s.keep_snapshots:
                c["bytes"] += imagen
        plan.bytes = sum(c["bytes"] for c in plan.by_camera.values())

    def apply(self, plan_id: int) -> int:
        """Apunta como pendiente lo que se enseñó, y solo eso."""
        with self._lock:
            plan, self._plan = self._plan, None
        if plan is None or plan.id != plan_id:
            raise StalePlan()
        with self.store._lock, self.store.tx():
            for e in plan.events:
                self.pipeline.register(e, source="backfill")
        self.store.set_state(self.CLAVE_ULTIMA, json.dumps(
            {"at": time.time(), "events": len(plan.events)}))
        parada = self.gap()
        if parada and plan.since <= parada["from"]:
            self.store.set_state(self.CLAVE_PARADA, "null")
        log.info("recuperación: %d evento(s) por traer", len(plan.events))
        return len(plan.events)

    def status(self) -> dict:
        return {"gap": self.gap(),
                "last": json.loads(self.store.get_state(self.CLAVE_ULTIMA) or "null"),
                "pending": self.store.backfill_pending()}
