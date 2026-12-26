"""Autenticación del panel.

Una contraseña, sin usuarios: esto lo usa quien tiene el NAS. Lo que importa no
es el modelo de permisos sino que **no se pueda leer el archivo sin ella**,
incluidos los ficheros de vídeo. Proteger el panel y dejar los MP4 sueltos sería
teatro: bastaría adivinar una URL.

La contraseña se guarda como hash PBKDF2 con sal, nunca en claro, ni siquiera en
el fichero de configuración.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time

log = logging.getLogger(__name__)

ITERATIONS = 240_000
COOKIE = "fv_session"
SESSION_TTL = 30 * 86400        # un mes: es un panel de casa, no un banco


def hash_password(password: str, salt: bytes | None = None) -> str:
    """`pbkdf2$iteraciones$sal$hash`, todo en base64."""
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"pbkdf2${ITERATIONS}${b64(salt)}${b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2":
            return False
        salt = base64.b64decode(salt_b64)
        esperado = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, int(iters))
    except (ValueError, TypeError):
        return False
    # Comparación en tiempo constante: comparar con == filtra información sobre
    # cuántos bytes iniciales acertó quien lo intenta.
    return hmac.compare_digest(dk, esperado)


class SessionStore:
    """Sesiones en memoria.

    Se pierden al reiniciar, y está bien: volver a escribir la contraseña una vez
    al mes es más barato que guardar sesiones en disco y tener que caducarlas,
    revocarlas y protegerlas.
    """

    def __init__(self, ttl: float = SESSION_TTL):
        self.ttl = ttl
        self._sesiones: dict[str, float] = {}
        self._lock = threading.Lock()

    def create(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sesiones[token] = time.time() + self.ttl
            self._limpiar()
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            caduca = self._sesiones.get(token)
            if caduca is None:
                return False
            if caduca < time.time():
                del self._sesiones[token]
                return False
            return True

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sesiones.pop(token, None)

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._sesiones)
            self._sesiones.clear()
        return n

    def _limpiar(self) -> None:
        ahora = time.time()
        for t in [t for t, c in self._sesiones.items() if c < ahora]:
            del self._sesiones[t]

    @property
    def count(self) -> int:
        with self._lock:
            self._limpiar()
            return len(self._sesiones)


class Throttle:
    """Retrasa los intentos repetidos desde una misma dirección.

    Sin esto, una contraseña de casa —que suele ser corta— se prueba entera en
    minutos. No bloquea: retrasa, que estorba al que insiste y no deja fuera a
    quien se equivocó dos veces.
    """

    def __init__(self, *, base: float = 0.5, max_delay: float = 8.0):
        self.base = base
        self.max_delay = max_delay
        self._fallos: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def delay_for(self, key: str) -> float:
        with self._lock:
            n, ultimo = self._fallos.get(key, (0, 0.0))
            if time.time() - ultimo > 900:      # se olvida a los quince minutos
                return 0.0
            return min(self.base * (2 ** max(0, n - 1)), self.max_delay) if n else 0.0

    def record_failure(self, key: str) -> None:
        with self._lock:
            n, _ = self._fallos.get(key, (0, 0.0))
            self._fallos[key] = (n + 1, time.time())

    def reset(self, key: str) -> None:
        with self._lock:
            self._fallos.pop(key, None)
