"""¿Hay una versión nueva?

Se pregunta una vez al día a la página de releases del proyecto. Solo avisa: de
instalarla se encarga ZimaOS, que es quien maneja el contenedor. Hacerlo desde aquí
pediría el control de Docker, que es el del NAS entero.

No se manda nada de la instalación, y sin internet simplemente no se sabe.
"""

from __future__ import annotations

import json
import logging
import re
import time

import httpx

from .db import Store
from .version import VERSION

log = logging.getLogger(__name__)

REPO = "https://github.com/charliejgallo/FrigateVault"
API = "https://api.github.com/repos/charliejgallo/FrigateVault/releases/latest"

CADA = 86400.0
SI_FALLA = 3600.0
NOTAS = 4000                    # caracteres: es un aviso, no un documento


def parse(v: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (v or "").strip())
    return tuple(map(int, m.groups())) if m else None


class UpdateChecker:
    CLAVE = "latest_release"

    def __init__(self, store: Store, *, enabled: bool = True, current: str = VERSION,
                 transport: httpx.BaseTransport | None = None):
        self.store, self.enabled, self.current = store, enabled, current
        self._transport = transport
        self._proxima = 0.0
        self._ultima: dict | None = None

    def _guardada(self) -> dict:
        if self._ultima is None:
            self._ultima = json.loads(self.store.get_state(self.CLAVE) or "{}")
        return self._ultima

    def step(self, *, now: float | None = None) -> bool:
        """Consulta si toca. Dice si se ha consultado."""
        now = time.time() if now is None else now
        # Lo guardado evita preguntar de nuevo en cada reinicio.
        if not self.enabled or now < max(self._proxima,
                                         self._guardada().get("checked_at", 0) + CADA):
            return False
        try:
            with httpx.Client(timeout=15, transport=self._transport,
                              headers={"User-Agent": "FrigateVault",
                                       "Accept": "application/vnd.github+json"}) as c:
                r = c.get(API)
                r.raise_for_status()
                d = r.json()
            if parse(d["tag_name"]) is None:
                raise ValueError(f"versión rara: {d['tag_name']!r}")
            url = str(d.get("html_url") or "")
            self._ultima = {
                "version": d["tag_name"].strip().lstrip("v"),
                "notes": str(d.get("body") or "").replace("\r\n", "\n").strip()[:NOTAS],
                "url": url if url.startswith(REPO + "/") else REPO + "/releases",
                "checked_at": now,
            }
            self.store.set_state(self.CLAVE, json.dumps(self._ultima))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
            # Un NAS sin salida a internet no está averiado: ni error ni aviso.
            self._proxima = now + SI_FALLA
            log.info("no se pudo mirar si hay versión nueva: %s", e)
        return True

    def status(self) -> dict:
        d = self._guardada() if self.enabled else {}
        nueva = parse(d.get("version", ""))
        actual = parse(self.current)
        hay = bool(nueva and actual and nueva > actual)
        return {"current": self.current, "enabled": self.enabled, "available": hay,
                "latest": d["version"] if hay else self.current,
                "notes": d["notes"] if hay else "",
                "url": d["url"] if hay else REPO + "/releases",
                "checked_at": d.get("checked_at", 0)}
