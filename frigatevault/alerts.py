"""Avisos: qué merece que alguien mire, y cuándo.

Dos errores fáciles al hacer esto. Uno es avisar de todo, y entonces se ignoran
los avisos. El otro es avisar solo de lo que falla ruidosamente, y entonces no
avisas de lo que más daño hace: que el servicio parezca sano y no esté haciendo
nada. Durante la puesta en marcha eso pasó dos veces —el share sin autenticar y
la cola llena— y en ambos casos el panel se veía perfecto porque a esas horas no
llegaban eventos.

De ahí `sin_archivar`: si pasan horas sin archivar un solo evento, algo va mal
aunque nada haya dado error. Qué cuenta como avería lo decide `health.py`; aquí
solo se decide cuándo decirlo.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from . import health as healthmod
from .i18n import N_, tr

log = logging.getLogger(__name__)

HORA = 3600.0


@dataclass(frozen=True)
class Alert:
    key: str
    severity: str        # aviso | grave
    title: str
    detail: str

    def as_dict(self, active: bool = True) -> dict:
        return {"key": self.key, "severity": self.severity, "title": self.title,
                "detail": self.detail, "active": active, "at": time.time()}


@dataclass
class AlertState:
    since: float
    last_notified: float
    alert: Alert


class AlertEngine:
    """Evalúa condiciones y avisa solo cuando cambian.

    Una alerta se anuncia al aparecer, se recuerda cada `remind` si sigue ahí, y
    se anuncia otra vez al resolverse: sin el aviso de resolución, quien recibió
    el primero no sabe nunca si aquello se arregló.
    """

    def __init__(self, *, publish=None, remind: float = 6 * HORA,
                 thresholds: healthmod.Thresholds | None = None):
        self.publish = publish
        self.remind = remind
        self.thresholds = thresholds
        self.active: dict[str, AlertState] = {}
        self.history: list[dict] = []

    # -- evaluación --------------------------------------------------------

    def evaluate(self, status: dict, forecast: dict, *, now: float | None = None) -> list[Alert]:
        """Los motivos del estado general, más lo que conviene saber sin que sea
        una avería. El criterio está en `health.py`, para que Home Assistant, el
        panel y los avisos no puedan contradecirse."""
        now = time.time() if now is None else now
        salud = healthmod.evaluate(status, self.thresholds, now=now)
        out = [Alert(i.key, "grave" if i.level == healthmod.PROBLEM else "aviso",
                     i.title, i.detail) for i in salud.issues]

        # Solo la primera vez que se va a llenar. Con el archivo ya en régimen se
        # purga todos los días y este aviso se repitió 291 veces.
        dias = forecast.get("days")
        if (isinstance(dias, (int, float)) and dias <= 7 and not forecast.get("purging")):
            out.append(Alert("purga_cerca", "aviso", tr("La purga empieza pronto"),
                             tr("En {0:.0f} día(s), y manda el {1}.",
                                dias, tr(forecast.get("binding", N_("límite"))))))
        return out

    # -- notificación ------------------------------------------------------

    def update(self, status: dict, forecast: dict, *, now: float | None = None) -> list[dict]:
        """Evalúa y anuncia lo que haya cambiado. Devuelve lo anunciado."""
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        actuales = {a.key: a for a in self.evaluate(status, forecast, now=now)}
        anunciados: list[dict] = []

        for key, alerta in actuales.items():
            st = self.active.get(key)
            if st is None:
                self.active[key] = AlertState(since=now, last_notified=now, alert=alerta)
                anunciados.append(alerta.as_dict(True))
                continue
            # Se recuerda lo grave. Una advertencia se dice una vez: repetirla
            # cada seis horas es la forma más rápida de que se ignoren todas.
            empeora = alerta.severity == "grave" and st.alert.severity != "grave"
            toca = (alerta.severity == "grave"
                    and now - st.last_notified >= self.remind)
            st.alert = alerta
            if empeora or toca:
                st.last_notified = now
                anunciados.append(alerta.as_dict(True))

        for key in list(self.active):
            if key not in actuales:
                alerta = self.active.pop(key).alert
                # Sin el aviso de resolución, quien recibió el primero nunca
                # sabe si aquello se arregló.
                anunciados.append(alerta.as_dict(False))

        for a in anunciados:
            self.history.append(a)
            if self.publish:
                try:
                    self.publish(a)
                except Exception:  # noqa: BLE001 - avisar no puede tumbar nada
                    log.debug("no se pudo publicar el aviso %s", a["key"], exc_info=True)
        del self.history[:-200]
        return anunciados

    @property
    def current(self) -> list[dict]:
        return [st.alert.as_dict(True) | {"since": st.since}
                for st in self.active.values()]
