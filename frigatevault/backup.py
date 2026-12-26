"""Copia de la base antes del primer arranque de cada versión.

ZimaOS sabe volver a la imagen anterior si falla la descarga, pero no deshace lo
que la versión nueva haya cambiado en la base. Con esta copia hay vuelta atrás.

La carpeta lleva el nombre de la versión que llega, no la fecha: si una versión
arranca y se cae en bucle, la copia buena es la primera y no se pisa.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from contextlib import closing

from .config import Config
from .updates import parse
from .version import VERSION

log = logging.getLogger(__name__)

CLAVE = "app_version"
CARPETA = "backups"
PREFIJO = "before-"
CONSERVAR = 2


def _version_guardada(con: sqlite3.Connection) -> str:
    try:
        r = con.execute("SELECT value FROM state WHERE key=?", (CLAVE,)).fetchone()
    except sqlite3.OperationalError:        # base anterior a esa tabla
        return ""
    return r[0] if r else ""


def before_upgrade(cfg: Config, config_path: str, *, version: str = VERSION) -> str:
    """Copia si esta versión no es la que escribió la base. Devuelve la carpeta.

    Hay que llamarla antes de abrir la base: al abrirla se migra. Que falle no
    impide arrancar: quedarse sin archivar es peor que quedarse sin copia.
    """
    if not os.path.exists(cfg.db_path):
        return ""
    raiz = os.path.join(os.path.dirname(cfg.db_path) or ".", CARPETA)
    destino = os.path.join(raiz, PREFIJO + version)
    parcial = destino + ".part"
    try:
        with closing(sqlite3.connect(cfg.db_path, timeout=30)) as con:
            antes = _version_guardada(con)
            if antes == version or os.path.isdir(destino):
                return ""
            ocupa = os.path.getsize(cfg.db_path)
            libre = shutil.disk_usage(os.path.dirname(cfg.db_path) or ".").free
            if libre < ocupa * 2 + 100 * 1024 ** 2:
                log.warning("sin sitio para copiar la base antes de actualizar: "
                            "hacen falta %d MiB", (ocupa * 2 >> 20) + 100)
                return ""
            shutil.rmtree(parcial, ignore_errors=True)
            os.makedirs(parcial, mode=0o700)
            with closing(sqlite3.connect(os.path.join(parcial, "frigatevault.db"))) as copia:
                con.backup(copia)
        for f in (config_path, cfg.dropbox_tokens_path):
            if os.path.exists(f):
                shutil.copy2(f, parcial)
        for f in os.listdir(parcial):
            os.chmod(os.path.join(parcial, f), 0o600)       # llevan credenciales
        os.replace(parcial, destino)
        log.info("base copiada en %s antes de pasar de %s a %s", destino,
                 antes or "una versión sin número", version)
        _podar(raiz, destino)
        return destino
    except (OSError, sqlite3.Error) as e:
        shutil.rmtree(parcial, ignore_errors=True)
        log.warning("no se pudo copiar la base antes de actualizar: %s", e)
        return ""


def _podar(raiz: str, nueva: str) -> None:
    """Deja las últimas. Solo toca carpetas hechas aquí."""
    hechas = [os.path.join(raiz, d) for d in os.listdir(raiz)
              if d.startswith(PREFIJO) and parse(d[len(PREFIJO):])]
    hechas.sort(key=lambda d: (d == nueva, os.path.getmtime(d)), reverse=True)
    for d in hechas[CONSERVAR:]:
        shutil.rmtree(d, ignore_errors=True)
