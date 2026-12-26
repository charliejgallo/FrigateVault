"""Carga de configuración.

Las credenciales viven aquí y en ningún otro sitio: los `__repr__` de las
dataclasses de conexión las omiten a propósito, para que no acaben en un log.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field, replace

log = logging.getLogger(__name__)

from . import i18n
from .auth import hash_password
from .filters import VideoFilter
from .health import Thresholds
from .mqtt import MqttConfig
from .pipeline import Settings
from .smb import SmbConfig

DEFAULT_PATH = os.environ.get("FV_CONFIG", "config.local.json")

# Prefijo de las variables de entorno. En un contenedor no hay nadie para editar
# un JSON antes del primer arranque, así que la configuración tiene que poder
# entrar entera por el entorno: es como CasaOS pide los datos al instalar.
ENV_PREFIX = "FV_"


def _env(nombre: str, por_defecto=None):
    return os.environ.get(ENV_PREFIX + nombre, por_defecto)


def write(raw: dict, path: str) -> None:
    """Guarda el fichero entero o no lo toca. Lleva credenciales: 600 desde que nace."""
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(raw, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def bootstrap(path: str = DEFAULT_PATH) -> bool:
    """Crea la configuración desde el entorno si aún no existe.

    Devuelve True si la ha creado. Las credenciales llegan por variables de
    entorno y acaban en un fichero con permisos 600; no se registran en ningún
    log ni se devuelven por la API.
    """
    if os.path.exists(path):
        return False
    host = _env("SMB_HOST")
    if not host:
        return False

    raw = {
        "smb": {
            "host": host,
            "share": _env("SMB_SHARE", "media"),
            "username": _env("SMB_USER", ""),
            "password": _env("SMB_PASS", ""),
            "frigate_root": _env("FRIGATE_ROOT", "frigate"),
            "frigate_db": _env("FRIGATE_DB", ""),
            "auth_protocol": _env("SMB_AUTH", "negotiate"),
        },
        "nas": {"archive_dir": _env("ARCHIVE_DIR", "/archive")},
        "mqtt": {
            "host": _env("MQTT_HOST") or host,
            "port": int(_env("MQTT_PORT", "1883")),
            "username": _env("MQTT_USER", ""),
            "password": _env("MQTT_PASS", ""),
            "topic": _env("MQTT_TOPIC", "frigate/events"),
        },
        "settings": {
            "pre_padding": float(_env("PRE_PADDING", "5")),
            "post_padding": float(_env("POST_PADDING", "5")),
            "settle_delay": float(_env("SETTLE_DELAY", "30")),
            "keep_snapshots": _env("KEEP_SNAPSHOTS", "1") not in ("0", "false", "no"),
            "keep_clean_copies": _env("KEEP_CLEAN", "0") not in ("0", "false", "no"),
        },
        "filter": {
            "enabled": _env("VIDEO_ENABLED", "1") not in ("0", "false", "no"),
            "cameras": [c for c in (_env("CAMERAS", "") or "").split(",") if c.strip()],
            "exclude_cameras": [c.strip() for c in (_env("EXCLUDE_CAMERAS", "") or "").split(",")
                                if c.strip()],
            "labels": [c.strip() for c in (_env("LABELS", "") or "").split(",") if c.strip()],
            "min_score": float(_env("MIN_SCORE", "0")),
            "min_duration": float(_env("MIN_DURATION", "0")),
            "max_duration": float(_env("MAX_DURATION", "0")),
            "hours": [int(h) for h in (_env("HOURS", "") or "").split(",") if h.strip()],
        },
        "retention": {
            "nas_days": int(_env("NAS_DAYS", "90")),
            "dropbox_days": int(_env("DROPBOX_DAYS", "7")),
            "max_bytes_nas": int(float(_env("MAX_GIB", "3072")) * 1024 ** 3),
        },
        "dropbox": {
            "enabled": _env("DROPBOX_ENABLED", "1") not in ("0", "false", "no"),
            "app_key": _env("DROPBOX_APP_KEY", ""),
            "remote_root": _env("DROPBOX_ROOT", "/FrigateVault"),
            "workers": int(_env("DROPBOX_WORKERS", "8")),
            "batch": int(_env("DROPBOX_BATCH", "40")),
            "tokens_path": _env("DROPBOX_TOKENS", "/config/dropbox_tokens.json"),
        },
        # Las instalaciones nuevas arrancan en inglés; las que ya existían, cuya
        # configuración no dice nada, siguen en español.
        "language": _env("LANG", "en"),
        "update_check": _env("UPDATE_CHECK", "1") not in ("0", "false", "no"),
        # Cuándo unos vídeos perdidos pasan de advertencia a problema.
        "health": {
            "many": int(_env("FAIL_MANY", "10")),
            "percent": float(_env("FAIL_PERCENT", "1")),
            "percent_min": int(_env("FAIL_PERCENT_MIN", "3")),
            "burst": int(_env("FAIL_BURST", "3")),
            "burst_minutes": float(_env("FAIL_BURST_MINUTES", "60")),
        },
        "homeassistant": {
            "enabled": _env("HA_ENABLED", "1") not in ("0", "false", "no"),
            "discovery_prefix": _env("HA_PREFIX", "homeassistant"),
            "node_id": _env("HA_NODE_ID", "frigatevault"),
        },
        # La contraseña llega en claro por el entorno y se guarda ya hasheada:
        # el fichero de configuración no debe contenerla nunca.
        "auth": {"password_hash": (hash_password(_env("PASSWORD"))
                                   if _env("PASSWORD") else "")},
        "db_path": _env("DB_PATH", "/config/frigatevault.db"),
    }
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    write(raw, path)
    return True


@dataclass
class Config:
    smb: SmbConfig
    mqtt: MqttConfig
    settings: Settings
    video_filter: VideoFilter
    db_path: str = "data/frigatevault.db"
    dropbox_app_key: str = ""
    dropbox_remote_root: str = "/FrigateVault"
    dropbox_tokens_path: str = "data/dropbox_tokens.json"
    dropbox_enabled: bool = True
    # Techo de subidas en paralelo. Es un techo, no un objetivo: el servicio
    # busca por su cuenta el mayor número que Dropbox aguante sin quejarse, y
    # con el límite en cuatro nunca averiguaría si admite más.
    dropbox_workers: int = 8
    dropbox_batch: int = 40      # ficheros por tanda
    ha_enabled: bool = True
    ha_discovery_prefix: str = "homeassistant"
    ha_node_id: str = "frigatevault"
    password_hash: str = ""      # vacío = panel abierto
    retention_days_nas: int = 90
    retention_days_dropbox: int = 7
    max_bytes_nas: int = 3 * 1024**4          # 3 TB
    health: Thresholds = field(default_factory=Thresholds)
    language: str = i18n.SOURCE
    # «share/ruta» de la base de Frigate, si no está donde se la busca.
    frigate_db: str = ""
    # Preguntar una vez al día a GitHub si hay versión nueva.
    update_check: bool = True
    _raw: dict = field(default_factory=dict, repr=False)

    @property
    def auth_required(self) -> bool:
        return bool(self.password_hash)

    def set_password(self, password: str, path: str = DEFAULT_PATH) -> None:
        """Guarda una contraseña nueva, ya hasheada, y la deja en el fichero."""
        self.password_hash = hash_password(password) if password else ""
        raw = dict(self._raw)
        raw.setdefault("auth", {})["password_hash"] = self.password_hash
        write(raw, path)
        self._raw = raw

    def with_login(self, which: str, username: str, password: str = ""):
        """La conexión `smb` o `mqtt` con otro usuario y contraseña.

        Sin contraseña vale la guardada. El servidor no se puede cambiar por aquí:
        así la guardada no puede acabar enviada a otro sitio.
        """
        actual = getattr(self, which)
        if not username:
            return replace(actual, username="", password="")
        return replace(actual, username=username, password=password or actual.password)

    def set_login(self, which: str, conn, path: str = DEFAULT_PATH) -> None:
        raw = dict(self._raw)
        raw[which] = {**raw.get(which, {}), "username": conn.username,
                      "password": conn.password}
        write(raw, path)
        self._raw = raw
        setattr(self, which, conn)

    def validate(self) -> list[str]:
        """Problemas de configuración, en lenguaje llano.

        La regla de que Dropbox retenga menos que el NAS es del proyecto, no de
        Dropbox: con ella el NAS nunca puede purgar algo que solo estuviera en la
        nube, y desaparece toda la maquinaria de invariantes que haría falta si no.
        """
        errores = []
        if self.retention_days_dropbox >= self.retention_days_nas:
            errores.append(
                f"la retención de Dropbox ({self.retention_days_dropbox} d) debe ser menor "
                f"que la del NAS ({self.retention_days_nas} d)")
        if self.settings.pre_padding < 0 or self.settings.post_padding < 0:
            errores.append("el padding no puede ser negativo")
        if self.max_bytes_nas <= 0:
            errores.append("el tope de espacio debe ser mayor que cero")
        return errores


def apply_env_password(cfg: "Config", path: str) -> bool:
    """Aplica `FV_PASSWORD` si todavía no hay ninguna configurada.

    `bootstrap()` no pisa una configuración existente —y hace bien: un reinicio
    no puede deshacer lo que se ajustó desde el panel—, pero eso dejaba sin
    forma de poner contraseña a una instalación ya en marcha salvo borrando el
    fichero. La variable actúa solo cuando no hay contraseña: si ya la hay, se
    ignora, para que quien la cambie desde el panel no se la vea revertida en el
    siguiente reinicio.
    """
    clave = _env("PASSWORD")
    if not clave or cfg.password_hash:
        return False
    cfg.set_password(clave, path)
    log.info("contraseña establecida desde el entorno")
    return True


def load(path: str = DEFAULT_PATH) -> Config:
    bootstrap(path)
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"no existe {path}. Copia config.example.json y rellena las credenciales, "
            f"o define las variables de entorno {ENV_PREFIX}SMB_HOST, {ENV_PREFIX}SMB_USER "
            f"y {ENV_PREFIX}SMB_PASS.")
    with open(path) as f:
        raw = json.load(f)

    s = raw["smb"]
    smb = SmbConfig(s["host"], s["share"], s["username"], s["password"],
                    port=int(s.get("port", 445)),
                    auth_protocol=s.get("auth_protocol", "negotiate"))

    m = raw.get("mqtt", {})
    mq = MqttConfig(m.get("host", s["host"]), int(m.get("port", 1883)),
                    m.get("username", ""), m.get("password", ""),
                    m.get("topic", "frigate/events"))

    st = raw.get("settings", {})
    settings = Settings(
        frigate_root=s.get("frigate_root", "frigate"),
        archive_dir=raw.get("nas", {}).get("archive_dir", "./archive"),
        pre_padding=float(st.get("pre_padding", 5.0)),
        post_padding=float(st.get("post_padding", 5.0)),
        keep_snapshots=bool(st.get("keep_snapshots", True)),
        keep_clean_copies=bool(st.get("keep_clean_copies", False)),
        precise=bool(st.get("precise", False)),
        settle_delay=float(st.get("settle_delay", 30.0)),
    )

    f = raw.get("filter", {})
    vf = VideoFilter(
        cameras=f.get("cameras", []),
        exclude_cameras=f.get("exclude_cameras", []),
        labels=f.get("labels", []),
        min_score=float(f.get("min_score", 0.0)),
        min_duration=float(f.get("min_duration", 0.0)),
        max_duration=float(f.get("max_duration", 0.0)),
        hours=f.get("hours", []),
        enabled=bool(f.get("enabled", True)),
    )

    r = raw.get("retention", {})
    dbx = raw.get("dropbox", {})
    cfg = Config(smb=smb, mqtt=mq, settings=settings, video_filter=vf,
                  dropbox_app_key=dbx.get("app_key", ""),
                  dropbox_remote_root=dbx.get("remote_root", "/FrigateVault"),
                  dropbox_tokens_path=dbx.get("tokens_path", "data/dropbox_tokens.json"),
                  dropbox_enabled=bool(dbx.get("enabled", True)),
                  dropbox_workers=int(dbx.get("workers", 8)),
                  dropbox_batch=int(dbx.get("batch", 40)),
                  ha_enabled=bool(raw.get("homeassistant", {}).get("enabled", True)),
                  ha_discovery_prefix=raw.get("homeassistant", {}).get(
                      "discovery_prefix", "homeassistant"),
                  ha_node_id=raw.get("homeassistant", {}).get("node_id", "frigatevault"),
                  password_hash=raw.get("auth", {}).get("password_hash", ""),
                  db_path=raw.get("db_path", "data/frigatevault.db"),
                  retention_days_nas=int(r.get("nas_days", 90)),
                  retention_days_dropbox=int(r.get("dropbox_days", 7)),
                  max_bytes_nas=int(r.get("max_bytes_nas", 3 * 1024**4)),
                  health=Thresholds.from_dict(raw.get("health")),
                  language=i18n.set_language(raw.get("language", i18n.SOURCE)),
                  frigate_db=s.get("frigate_db", ""),
                  update_check=bool(raw.get("update_check", True)),
                  _raw=raw)
    apply_env_password(cfg, path)
    return cfg
