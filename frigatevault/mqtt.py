"""Escucha de `frigate/events`.

Es la vía rápida de detección, y la única fiable: `inotify` no funciona sobre
CIFS (el kernel local no recibe eventos de un servidor remoto) y la API de
Frigate no es alcanzable desde la red en esta instalación.

Solo interesa la fase `end`: es cuando el evento está cerrado y su `end_time` es
definitivo. Actuar en `new` obligaría a re-ensamblar cada vez que el evento crece.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

import paho.mqtt.client as mqtt

from .i18n import tr

log = logging.getLogger(__name__)


class MqttError(RuntimeError):
    pass


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int = 1883
    username: str = ""
    password: str = ""
    topic: str = "frigate/events"
    # Un client_id fijo es una trampa: si otra instancia (o esta misma tras un
    # corte, antes de que el broker expire la sesión previa) se conecta con el
    # mismo, el broker expulsa a la anterior y las dos se pelean en bucle sin
    # que salte ningún error; simplemente dejan de llegar eventos. Verificado
    # contra el broker real.
    client_id: str = ""

    def __repr__(self) -> str:
        return f"MqttConfig(host={self.host!r}, port={self.port}, topic={self.topic!r})"


@dataclass(frozen=True)
class Will:
    """Testamento: lo que el broker publica si perdemos la conexión.

    Sin esto, Home Assistant mostraría los últimos valores para siempre y un
    servicio caído parecería un servicio tranquilo.
    """

    topic: str
    payload: str = "offline"
    online: str = "online"


@dataclass(frozen=True)
class Event:
    event_id: str
    camera: str
    label: str
    start_time: float
    end_time: float | None
    score: float
    has_snapshot: bool
    has_clip: bool

    @classmethod
    def from_payload(cls, payload: dict) -> "Event | None":
        """Extrae el evento del mensaje, o None si no es una fase `end` utilizable."""
        tipo = payload.get("type")
        after = payload.get("after") or {}
        if not after:
            return None
        # Frigate marca el tipo en la raíz; en versiones antiguas hay que
        # deducirlo de que `end_time` ya tenga valor.
        if tipo not in (None, "end") or after.get("end_time") is None:
            return None
        try:
            data = after.get("data") or {}
            return cls(
                event_id=after["id"],
                camera=after["camera"],
                label=after.get("label") or "",
                start_time=float(after["start_time"]),
                end_time=float(after["end_time"]),
                score=float(data.get("top_score") or after.get("top_score") or 0.0),
                has_snapshot=bool(after.get("has_snapshot")),
                has_clip=bool(after.get("has_clip")),
            )
        except (KeyError, TypeError, ValueError):
            log.warning("mensaje de evento no interpretable: %.200s", payload)
            return None


def check_login(cfg: MqttConfig, timeout: float = 8.0) -> None:
    """Prueba usuario y contraseña con una conexión aparte, sin tocar la que escucha."""
    listo, respuesta = threading.Event(), []
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, clean_session=True,
                    client_id=f"frigatevault-test-{uuid.uuid4().hex[:8]}")
    c.connect_timeout = timeout
    if cfg.username:
        c.username_pw_set(cfg.username, cfg.password)

    def conectado(client, userdata, flags, rc, properties=None):
        respuesta.append(rc)
        listo.set()

    c.on_connect = conectado
    try:
        try:
            c.connect(cfg.host, cfg.port, keepalive=30)
        except OSError as e:
            raise MqttError(tr("no se pudo conectar a {0}: {1}", cfg.host, e)) from e
        c.loop_start()
        if not listo.wait(timeout):
            raise MqttError(tr("no se pudo conectar a {0}: {1}", cfg.host,
                               tr("no contesta")))
        if respuesta[0] != 0:
            raise MqttError(tr("el servidor rechazó ese usuario o contraseña"))
    finally:
        c.disconnect()
        c.loop_stop()


class EventListener:
    """Suscriptor con reconexión automática."""

    def __init__(self, cfg: MqttConfig, on_event: Callable[[Event], None],
                 will: "Will | None" = None):
        self.cfg = cfg
        self.on_event = on_event
        self.will = will
        self.last_message: float = 0.0
        # Contadores de salud: el panel necesita distinguir "no pasa nada" de
        # "no me está llegando nada", que se ven igual desde fuera.
        self.messages: int = 0
        self.events: int = 0
        self.connected = threading.Event()
        # Desde cuándo no hay conexión; None mientras la haya.
        self.down_since: float | None = time.time()
        # Qué contestó el broker si está vivo pero no nos deja entrar.
        self.rejected = ""
        # Frigate publica retenido si está vivo, con su propio testamento: es la
        # diferencia entre «no pasa nadie por la puerta» y «Frigate está parado».
        base = cfg.topic.rsplit("/", 1)[0] if "/" in cfg.topic else ""
        self.availability_topic = f"{base}/available" if base else ""
        self.frigate_offline_since: float | None = None
        cid = cfg.client_id or f"frigatevault-{uuid.uuid4().hex[:8]}"
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                   client_id=cid, clean_session=True)
        self._client.reconnect_delay_set(min_delay=1, max_delay=60)
        if cfg.username:
            self._client.username_pw_set(cfg.username, cfg.password)
        if will:
            # Se registra antes de conectar; después ya no vale.
            self._client.will_set(will.topic, will.payload, qos=1, retain=True)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            client.subscribe(self.cfg.topic, qos=1)
            if self.availability_topic:
                client.subscribe(self.availability_topic, qos=1)
            self.connected.set()
            self.down_since = None
            self.rejected = ""
            if self.will:
                client.publish(self.will.topic, self.will.online, qos=1, retain=True)
            log.info("MQTT conectado, suscrito a %s", self.cfg.topic)
        else:
            log.error("MQTT rechazó la conexión: %s", rc)
            self.rejected = str(rc)

    def _on_disconnect(self, client, userdata, flags, rc, properties=None):
        self.connected.clear()
        if self.down_since is None:       # un intento fallido no reinicia la cuenta
            self.down_since = time.time()
        log.warning("MQTT desconectado (%s); reintentando", rc)

    def _on_message(self, client, userdata, msg):
        if msg.topic == self.availability_topic:
            if msg.payload.decode("utf-8", "replace").strip() == "offline":
                self.frigate_offline_since = self.frigate_offline_since or time.time()
            else:
                self.frigate_offline_since = None
            return
        self.last_message = time.time()
        self.messages += 1
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            log.warning("mensaje MQTT ilegible en %s", msg.topic)
            return
        ev = Event.from_payload(payload)
        if ev is None:
            return
        self.events += 1
        try:
            self.on_event(ev)
        except Exception:  # noqa: BLE001 - un evento malo no puede tumbar la escucha
            log.exception("fallo procesando el evento %s", ev.event_id)

    def start(self) -> None:
        self._client.connect_async(self.cfg.host, self.cfg.port, keepalive=60)
        self._client.loop_start()

    def publish(self, topic: str, payload: str, *, retain: bool = False,
                qos: int = 0) -> bool:
        """Publica por la misma conexión. Devuelve si salió."""
        if not self.connected.is_set():
            return False
        try:
            info = self._client.publish(topic, payload, qos=qos, retain=retain)
            return info.rc == mqtt.MQTT_ERR_SUCCESS
        except Exception:  # noqa: BLE001 - publicar nunca puede tumbar el servicio
            log.debug("no se pudo publicar en %s", topic, exc_info=True)
            return False

    def set_login(self, cfg: MqttConfig) -> None:
        """Vuelve a conectar con otras credenciales."""
        self.stop()
        self.connected.clear()
        self.rejected = ""
        self.down_since = time.time()
        self.cfg = cfg
        self._client.username_pw_set(cfg.username or None, cfg.password or None)
        self.start()

    def stop(self) -> None:
        if self.will:
            self._client.publish(self.will.topic, self.will.payload, qos=1, retain=True)
        self._client.loop_stop()
        self._client.disconnect()

    def wait_connected(self, timeout: float = 10.0) -> bool:
        return self.connected.wait(timeout)
