"""Sensores en Home Assistant por MQTT Discovery.

Convierte FrigateVault en una pieza más de la instalación en vez de un panel
aparte que hay que acordarse de mirar: desde HA se pueden montar avisos,
automatizaciones y tarjetas con los mismos datos.

Se publica **un solo topic de estado** con todo el JSON y cada sensor lo lee con
su `value_template`. Con quince sensores, un topic por cada uno multiplicaría el
tráfico y las retenciones sin ganar nada.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from . import health as healthmod
from . import i18n
from .i18n import N_, tr
from .version import VERSION

log = logging.getLogger(__name__)

DISCOVERY_PREFIX = "homeassistant"
NODE_ID = "frigatevault"

GIB = 1024 ** 3


@dataclass(frozen=True)
class Sensor:
    key: str             # campo del JSON y `unique_id`: no cambia nunca
    slug: str            # nombre de la entidad si el idioma no es el español
    name: str
    unit: str = ""
    icon: str = ""
    device_class: str = ""
    state_class: str = ""
    entity_category: str = ""


# El orden es el que verá quien abra el dispositivo en HA: primero lo que se
# mira a diario, al final el diagnóstico.
SENSORS: list[Sensor] = [
    Sensor("estado", "state", N_("Estado"), icon="mdi:shield-check"),
    Sensor("motivo", "reason", N_("Motivo del estado"), icon="mdi:text-box-outline"),
    Sensor("sin_sincronizar", "unsynced_videos", N_("Vídeos sin sincronizar"), "", "mdi:video-off",
           state_class="measurement"),
    Sensor("ficheros", "files", N_("Ficheros archivados"), "", "mdi:file-multiple", state_class="measurement"),
    Sensor("espacio_usado", "used_space", N_("Espacio usado"), "GiB", "mdi:harddisk", state_class="measurement"),
    Sensor("espacio_pct", "used_space_pct", N_("Espacio usado (%)"), "%", "mdi:gauge", state_class="measurement"),
    Sensor("dias_hasta_purga", "days_until_purge", N_("Días hasta la purga"), "d", "mdi:calendar-clock"),
    Sensor("manda", "limited_by", N_("Qué limita la retención"), icon="mdi:scale-balance"),
    Sensor("ritmo_diario", "daily_rate", N_("Ritmo de archivado"), "GiB", "mdi:chart-line",
           state_class="measurement"),
    Sensor("eventos_hoy", "events_today", N_("Eventos hoy"), "", "mdi:motion-sensor",
           state_class="total_increasing"),
    Sensor("archivados_hoy", "archived_today", N_("Archivados hoy"), "", "mdi:content-save-check",
           state_class="total_increasing"),
    Sensor("cola", "queue", N_("Cola de archivado"), "", "mdi:tray-full",
           state_class="measurement", entity_category="diagnostic"),
    Sensor("dropbox_cola", "dropbox_queue", N_("Cola de Dropbox"), "", "mdi:cloud-upload",
           state_class="measurement", entity_category="diagnostic"),
    Sensor("dropbox_ficheros", "dropbox_files", N_("Ficheros en Dropbox"), "", "mdi:cloud-check",
           state_class="measurement", entity_category="diagnostic"),
    Sensor("errores", "errors", N_("Errores"), "", "mdi:alert-circle",
           state_class="measurement", entity_category="diagnostic"),
    Sensor("huecos", "gaps", N_("Huecos de grabación"), "", "mdi:filmstrip-off",
           state_class="measurement", entity_category="diagnostic"),
    Sensor("por_evento", "seconds_per_event", N_("Segundos por evento"), "s", "mdi:timer-outline",
           state_class="measurement", entity_category="diagnostic"),
]

BINARY_SENSORS = [
    ("problema", "problem", N_("Problema"), "problem", "mdi:alert"),
    ("mqtt", "mqtt", N_("Conexión con Frigate"), "connectivity",
     "mdi:transit-connection-variant"),
]

UPDATE = ("version", "version", N_("Versión"))


class HaDiscovery:
    def __init__(self, publish, *, prefix: str = DISCOVERY_PREFIX, node_id: str = NODE_ID,
                 version: str = VERSION, updates: bool = True):
        self.publish = publish          # callable(topic, payload, retain=…)
        self.prefix = prefix.strip("/")
        self.node = node_id
        self.version = version
        self.updates = updates
        self.announced = False

    # -- topics ------------------------------------------------------------

    @property
    def state_topic(self) -> str:
        return f"{self.node}/state"

    @property
    def update_topic(self) -> str:
        return f"{self.node}/update"

    @property
    def availability_topic(self) -> str:
        return f"{self.node}/availability"

    def _device(self) -> dict:
        return {
            "identifiers": [self.node],
            "name": "FrigateVault",
            "manufacturer": "FrigateVault",
            "model": tr("Archivador de eventos de Frigate"),
            "sw_version": self.version,
        }

    def _object_id(self, key: str, slug: str) -> str:
        """El nombre con que HA crea la entidad la primera vez. Las que ya
        existen no lo cambian aunque se cambie el idioma."""
        return f"{self.node}_{key if i18n.language() == i18n.SOURCE else slug}"

    # -- anuncio -----------------------------------------------------------

    def announce(self) -> int:
        """Publica la configuración de cada entidad. Retenida, para que HA la
        encuentre aunque arranque después que nosotros."""
        n = 0
        for s in SENSORS:
            cfg = {
                "name": tr(s.name),
                "unique_id": f"{self.node}_{s.key}",
                # Home Assistant va cambiando `object_id` por `default_entity_id`.
                # Se mandan los dos; las entidades que ya existen no cambian de
                # nombre, porque las reconoce por `unique_id`.
                "object_id": self._object_id(s.key, s.slug),
                "default_entity_id": f"sensor.{self._object_id(s.key, s.slug)}",
                "state_topic": self.state_topic,
                "value_template": f"{{{{ value_json.{s.key} }}}}",
                "availability_topic": self.availability_topic,
                "device": self._device(),
            }
            if s.unit:
                cfg["unit_of_measurement"] = s.unit
            if s.icon:
                cfg["icon"] = s.icon
            if s.device_class:
                cfg["device_class"] = s.device_class
            if s.state_class:
                cfg["state_class"] = s.state_class
            if s.entity_category:
                cfg["entity_category"] = s.entity_category
            if self.publish(f"{self.prefix}/sensor/{self.node}/{s.key}/config",
                            json.dumps(cfg, ensure_ascii=False), retain=True):
                n += 1

        for key, slug, name, clase, icono in BINARY_SENSORS:
            cfg = {
                "name": tr(name),
                "unique_id": f"{self.node}_{key}",
                "object_id": self._object_id(key, slug),
                "default_entity_id": f"binary_sensor.{self._object_id(key, slug)}",
                "state_topic": self.state_topic,
                "value_template": f"{{{{ value_json.{key} }}}}",
                "payload_on": "ON", "payload_off": "OFF",
                "device_class": clase, "icon": icono,
                "availability_topic": self.availability_topic,
                "entity_category": "diagnostic",
                "device": self._device(),
            }
            if self.publish(f"{self.prefix}/binary_sensor/{self.node}/{key}/config",
                            json.dumps(cfg, ensure_ascii=False), retain=True):
                n += 1

        if self.updates:
            # Sin `command_topic`: Home Assistant enseña que hay versión nueva,
            # pero instalarla es cosa de ZimaOS.
            cfg = {
                "name": tr(UPDATE[2]),
                "unique_id": f"{self.node}_{UPDATE[0]}",
                "object_id": self._object_id(*UPDATE[:2]),
                "default_entity_id": f"update.{self._object_id(*UPDATE[:2])}",
                "state_topic": self.update_topic,
                "availability_topic": self.availability_topic,
                "entity_category": "diagnostic",
                "device": self._device(),
            }
            if self.publish(f"{self.prefix}/update/{self.node}/{UPDATE[0]}/config",
                            json.dumps(cfg, ensure_ascii=False), retain=True):
                n += 1

        self.announced = n > 0
        if self.announced:
            log.info("publicados %d sensores en Home Assistant", n)
        return n

    def remove(self) -> None:
        """Borra las entidades de HA: un config vacío las retira."""
        for s in SENSORS:
            self.publish(f"{self.prefix}/sensor/{self.node}/{s.key}/config", "", retain=True)
        for key, *_ in BINARY_SENSORS:
            self.publish(f"{self.prefix}/binary_sensor/{self.node}/{key}/config",
                         "", retain=True)
        self.publish(f"{self.prefix}/update/{self.node}/{UPDATE[0]}/config", "", retain=True)

    # -- estado ------------------------------------------------------------

    def publish_state(self, estado: dict) -> bool:
        return self.publish(self.state_topic, json.dumps(estado, ensure_ascii=False),
                            retain=True)

    def publish_update(self, u: dict) -> bool:
        if not self.updates:
            return False
        return self.publish(self.update_topic, json.dumps({
            "installed_version": u["current"], "latest_version": u["latest"],
            "title": "FrigateVault", "release_url": u["url"],
            "release_summary": u["notes"][:255],        # el tope de Home Assistant
        }, ensure_ascii=False), retain=True)


def build_state(status: dict, forecast: dict, hoy: dict) -> dict:
    """Traduce el estado interno a lo que se publica.

    Se redondea aquí y no en la plantilla del sensor: los valores llegan a HA
    listos para mostrar, y las automatizaciones comparan números limpios.
    """
    c = status.get("counters", {})
    d = status.get("dropbox", {}) or {}
    m = status.get("mqtt", {}) or {}
    # El servicio ya lo trae calculado; se recalcula solo si falta.
    salud = status.get("health") or healthmod.evaluate(status).as_dict()

    usado = forecast.get("used_bytes", 0)
    tope = forecast.get("quota_bytes", 1) or 1
    pct = 100.0 * usado / tope

    dias = forecast.get("days")
    return {
        "estado": tr(salud["state"]),
        "motivo": salud["reason"],
        "detalle": salud["reason"],        # nombre antiguo, por si alguien lo lee
        # Solo las fallas de conjunto. Una advertencia se ve en `estado` y en el
        # número de vídeos, pero no enciende nada.
        "problema": "ON" if salud["state"] == healthmod.PROBLEM else "OFF",
        "sin_sincronizar": (status.get("failures") or {}).get("total", 0),
        "mqtt": "ON" if m.get("connected") else "OFF",
        "ficheros": status.get("totals", {}).get("files", 0),
        "espacio_usado": round(usado / GIB, 2),
        "espacio_pct": round(pct, 2),
        # `days` es None cuando el límite no se alcanza nunca; se manda
        # "unknown" para que HA no lo tome por cero.
        "dias_hasta_purga": round(dias, 1) if isinstance(dias, (int, float)) else "unknown",
        "manda": tr(forecast.get("binding", N_("desconocido"))),
        "ritmo_diario": round(forecast.get("daily_bytes", 0) / GIB, 2),
        "eventos_hoy": hoy.get("eventos", 0),
        "archivados_hoy": hoy.get("archivados", 0),
        "cola": status.get("queue", 0),
        "dropbox_cola": d.get("pending", 0),
        "dropbox_ficheros": d.get("files", 0),
        "errores": c.get("errors", 0),
        "huecos": c.get("gaps", 0),
        "por_evento": c.get("median_seconds", 0),
        "actualizado": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
