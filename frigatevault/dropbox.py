"""Cliente de Dropbox: autorización, subida y borrado.

Sin el SDK oficial: son cinco llamadas HTTP y el SDK arrastra dependencias que
no compensan dentro de un contenedor pequeño.

La autorización usa **PKCE**, no el flujo con secreto de aplicación. Un secreto
metido en un contenedor doméstico no es un secreto, y con PKCE no hace falta:
basta la clave pública de la app. Se pide `token_access_type=offline` porque los
access tokens caducan a las cuatro horas y el servicio tiene que sobrevivir solo.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

import httpx

from .i18n import tr

log = logging.getLogger(__name__)

AUTH_URL = "https://www.dropbox.com/oauth2/authorize"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
API = "https://api.dropboxapi.com/2"
CONTENT = "https://content.dropboxapi.com/2"

# Por encima de esto hay que subir por sesión y en trozos. Dropbox admite 150 MB
# en la llamada simple; se deja margen.
SIMPLE_LIMIT = 140 * 1024 * 1024
CHUNK = 8 * 1024 * 1024


class DropboxError(RuntimeError):
    pass


class DropboxAuthError(DropboxError):
    """Hay que volver a autorizar o arreglar los permisos de la app.

    Se distingue de un fallo normal porque **reintentar no lo arregla**: hasta que
    alguien toque la app en Dropbox, todas las subidas fallarán igual. Tratarlo
    como fallo del fichero gastaría los reintentos de la cola entera y dejaría
    todo marcado como atascado por un problema que no era de los ficheros.
    """


class DropboxNetworkError(DropboxError):
    """No se llegó a hablar con Dropbox: timeout, conexión caída, DNS.

    Es lo contrario de `DropboxAuthError`: **reintentar sí lo arregla**, y el
    fichero no tiene la culpa. Antes httpx lo dejaba escapar tal cual y un
    `WriteTimeout` suelto abortaba la tanda entera con un traceback en el log;
    y si pasaba al renovar el token, nadie lo distinguía de un problema de
    autorización.
    """


class DropboxFull(DropboxError):
    """No cabe nada más. Afecta a la cola entera, no a este fichero."""


class RateLimited(DropboxError):
    def __init__(self, retry_after: float):
        super().__init__(f"Dropbox pide esperar {retry_after:.0f}s")
        self.retry_after = retry_after


@dataclass
class Tokens:
    app_key: str = ""
    refresh_token: str = ""
    access_token: str = ""
    expires_at: float = 0.0
    account: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.app_key and self.refresh_token)

    def __repr__(self) -> str:      # nunca a un log
        return (f"Tokens(app_key={'sí' if self.app_key else 'no'}, "
                f"refresh={'sí' if self.refresh_token else 'no'}, account={self.account!r})")


def pkce_pair() -> tuple[str, str]:
    """`(verifier, challenge)` para PKCE S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def authorize_url(app_key: str, challenge: str) -> str:
    from urllib.parse import urlencode
    return AUTH_URL + "?" + urlencode({
        "client_id": app_key,
        "response_type": "code",
        "token_access_type": "offline",     # sin esto no hay refresh token
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


class TokenStore:
    """Guarda los tokens en disco, solo para el dueño del fichero."""

    def __init__(self, path: str):
        self.path = path

    def load(self) -> Tokens:
        if not os.path.exists(self.path):
            return Tokens()
        try:
            with open(self.path) as f:
                d = json.load(f)
            return Tokens(**{k: d.get(k, v) for k, v in Tokens().__dict__.items()})
        except (OSError, json.JSONDecodeError, TypeError):
            log.warning("no se pudieron leer los tokens de Dropbox; hay que reautorizar")
            return Tokens()

    def save(self, t: Tokens) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(t.__dict__, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


class DropboxClient:
    def __init__(self, store: TokenStore, *, timeout: float = 60.0):
        self.store = store
        self.tokens = store.load()
        self._lock = threading.Lock()
        self._client = httpx.Client(timeout=timeout)
        self._space_cache: dict | None = None
        self._space_at = 0.0

    def close(self) -> None:
        self._client.close()

    def _post(self, url: str, **kw) -> httpx.Response:
        """Toda la red pasa por aquí, para que un corte tenga un único nombre.

        Reintentar una subida cortada es seguro: se sube con `mode=overwrite`,
        así que si la respuesta se perdió pero el fichero llegó, el reintento lo
        pisa en vez de dejar un duplicado.
        """
        try:
            return self._client.post(url, **kw)
        except httpx.TransportError as e:
            raise DropboxNetworkError(
                tr("sin conexión con Dropbox ({0})", type(e).__name__)) from e

    @property
    def configured(self) -> bool:
        return self.tokens.configured

    # -- autorización ------------------------------------------------------

    def exchange_code(self, app_key: str, code: str, verifier: str) -> Tokens:
        r = self._post(TOKEN_URL, data={
            "code": code.strip(), "grant_type": "authorization_code",
            "client_id": app_key, "code_verifier": verifier,
        })
        if r.status_code != 200:
            raise DropboxAuthError(tr("Dropbox rechazó el código: {0}", r.text[:300]))
        d = r.json()
        if not d.get("refresh_token"):
            raise DropboxAuthError(
                tr("Dropbox no devolvió refresh token. La autorización debe pedirse "
                  "con token_access_type=offline."))
        t = Tokens(app_key=app_key, refresh_token=d["refresh_token"],
                   access_token=d.get("access_token", ""),
                   expires_at=time.time() + float(d.get("expires_in", 14400)) - 300,
                   account=d.get("account_id", ""))
        with self._lock:
            self.tokens = t
            self.store.save(t)
        return t

    def _access_token(self) -> str:
        """Token vigente, renovándolo si toca.

        Se renueva cinco minutos antes de que caduque: una subida larga no puede
        empezar con un token que expira a mitad.
        """
        with self._lock:
            t = self.tokens
            if not t.configured:
                raise DropboxAuthError(tr("Dropbox no está autorizado todavía"))
            if t.access_token and time.time() < t.expires_at:
                return t.access_token
            r = self._post(TOKEN_URL, data={
                "grant_type": "refresh_token", "refresh_token": t.refresh_token,
                "client_id": t.app_key,
            })
            if r.status_code != 200:
                raise DropboxAuthError(
                    tr("no se pudo renovar el acceso ({0}); hay que reautorizar",
                      r.status_code))
            d = r.json()
            t.access_token = d["access_token"]
            t.expires_at = time.time() + float(d.get("expires_in", 14400)) - 300
            self.store.save(t)
            return t.access_token

    def forget(self) -> None:
        with self._lock:
            self.tokens = Tokens()
            if os.path.exists(self.store.path):
                os.remove(self.store.path)

    # -- llamadas ----------------------------------------------------------

    def _headers(self, arg: dict | None = None, content: bool = False) -> dict:
        h = {"Authorization": f"Bearer {self._access_token()}"}
        if content:
            h["Dropbox-API-Arg"] = json.dumps(arg or {}, ensure_ascii=True)
            h["Content-Type"] = "application/octet-stream"
        return h

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code == 429:
            espera = float(r.headers.get("Retry-After", 60))
            raise RateLimited(espera)
        if r.status_code == 401:
            raise DropboxAuthError(tr("Dropbox rechazó el acceso; hay que reautorizar"))
        if r.status_code >= 500:
            # Avería suya, no de lo que se sube: como si no hubiera red.
            raise DropboxNetworkError(tr("Dropbox tiene problemas (HTTP {0})", r.status_code))
        if r.status_code >= 400:
            texto = r.text[:600]
            if "insufficient_space" in texto:
                raise DropboxFull(tr("no queda espacio en Dropbox"))
            # Falta un permiso en la app: es de configuración, no del fichero.
            if "required scope" in texto or "missing_scope" in texto:
                permiso = ""
                m = re.search(r"scope '([^']+)'", texto)
                if m:
                    permiso = f" '{m.group(1)}'"
                raise DropboxAuthError(
                    tr("a tu app de Dropbox le falta el permiso{0}. Márcalo en la pestaña "
                      "Permissions, pulsa Submit, y vuelve a autorizar aquí: el token "
                      "actual se emitió sin ese permiso y no lo gana solo.",
                      permiso))
            raise DropboxError(tr("Dropbox devolvió {0}: {1}", r.status_code, texto[:300]))
        return r

    def account(self) -> dict:
        r = self._check(self._post(f"{API}/users/get_current_account",
                                          headers=self._headers(), json=None))
        return r.json()

    def space_usage(self, *, max_age: float = 300.0) -> dict:
        """Espacio en Dropbox, cacheado.

        Es una petición de red, y se pedía en cada consulta de estado —que el
        panel hace cada cinco segundos y el healthcheck cada minuto—. Con la
        conexión ocupada subiendo ficheros esa llamada tardaba quince segundos,
        y el servicio entero parecía colgado por preguntar algo que cambia una
        vez cada varios minutos.
        """
        ahora = time.time()
        with self._lock:
            if self._space_cache and ahora - self._space_at < max_age:
                return self._space_cache
        r = self._check(self._post(f"{API}/users/get_space_usage",
                                          headers=self._headers(), json=None))
        d = r.json()
        asignado = d.get("allocation", {})
        total = asignado.get("allocated") or asignado.get("individual", {}).get("allocated", 0)
        out = {"used": d.get("used", 0), "allocated": total}
        with self._lock:
            self._space_cache = out
            self._space_at = ahora
        return out

    def upload(self, local_path: str, remote_path: str) -> dict:
        """Sube un fichero. Elige llamada simple o por sesión según el tamaño."""
        size = os.path.getsize(local_path)
        if size <= SIMPLE_LIMIT:
            return self._upload_simple(local_path, remote_path)
        return self._upload_session(local_path, remote_path, size)

    def _upload_simple(self, local_path: str, remote_path: str) -> dict:
        arg = {"path": remote_path, "mode": "overwrite", "mute": True,
               "autorename": False}
        with open(local_path, "rb") as f:
            r = self._check(self._post(
                f"{CONTENT}/files/upload", headers=self._headers(arg, content=True),
                content=f.read()))
        return r.json()

    def _upload_session(self, local_path: str, remote_path: str, size: int) -> dict:
        with open(local_path, "rb") as f:
            primero = f.read(CHUNK)
            r = self._check(self._post(
                f"{CONTENT}/files/upload_session/start",
                headers=self._headers({"close": False}, content=True), content=primero))
            sid = r.json()["session_id"]
            offset = len(primero)

            while offset < size:
                trozo = f.read(CHUNK)
                if not trozo:
                    break
                self._check(self._post(
                    f"{CONTENT}/files/upload_session/append_v2",
                    headers=self._headers(
                        {"cursor": {"session_id": sid, "offset": offset}, "close": False},
                        content=True),
                    content=trozo))
                offset += len(trozo)

            r = self._check(self._post(
                f"{CONTENT}/files/upload_session/finish",
                headers=self._headers({
                    "cursor": {"session_id": sid, "offset": offset},
                    "commit": {"path": remote_path, "mode": "overwrite",
                               "mute": True, "autorename": False},
                }, content=True), content=b""))
        return r.json()

    MAX_LOTE = 1000             # lo que admite `delete_batch` por petición

    def delete_start(self, paths: list[str]) -> tuple[str, list[str] | None]:
        """Pide borrar un lote y vuelve enseguida: (trabajo, None), o bien
        ("", resultado) si Dropbox lo resolvió en el acto.

        El trabajo sigue en Dropbox a su ritmo, que es lento: medido, entre 4 y 6
        ficheros por segundo. Mil son unos cuatro minutos, demasiado para
        esperarlos parado.
        """
        r = self._check(self._post(f"{API}/files/delete_batch", headers=self._headers(),
                                   json={"entries": [{"path": p} for p in paths]})).json()
        if r.get(".tag") == "async_job_id":
            return r["async_job_id"], None
        return "", self._borrados(r, len(paths))

    def delete_check(self, job: str, n: int) -> list[str] | None:
        """Cómo va un lote de `n`: None si sigue; si acabó, el error de cada uno
        o "" si se borró."""
        r = self._check(self._post(f"{API}/files/delete_batch/check",
                                   headers=self._headers(),
                                   json={"async_job_id": job})).json()
        return None if r.get(".tag") == "in_progress" else self._borrados(r, n)

    @staticmethod
    def _borrados(r: dict, n: int) -> list[str]:
        entradas = r.get("entries")
        if r.get(".tag") != "complete" or entradas is None or len(entradas) != n:
            raise DropboxError(tr("Dropbox no pudo borrar el lote: {0}", str(r)[:200]))
        out = []
        for e in entradas:
            texto = "" if e.get(".tag") == "success" else json.dumps(e)
            # Que ya no esté es el resultado buscado, no un fallo.
            out.append("" if "not_found" in texto else texto[:200])
        return out

    def delete_batch(self, paths: list[str], *, timeout: float = 1800.0) -> list[str]:
        """Borra un lote y espera a que acabe. Para la línea de comandos."""
        if not paths:
            return []
        job, out = self.delete_start(paths)
        fin, espera = time.time() + timeout, 0.5
        while out is None:
            if time.time() > fin:
                # Puede que termine igual: la próxima vez saldrán como «ya no
                # están», que cuenta como borrado.
                raise DropboxNetworkError(tr("Dropbox no terminó de borrar a tiempo"))
            time.sleep(espera)
            espera = min(espera * 1.5, 5.0)
            out = self.delete_check(job, len(paths))
        return out
