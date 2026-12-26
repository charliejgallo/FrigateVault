"""Cliente SMB en userspace.

Sin montajes y sin privilegios: montar CIFS dentro de un contenedor exigiría
`CAP_SYS_ADMIN` y desactivar apparmor, que en ZimaOS es frágil y ata la app a que
el host tenga el montaje bien puesto. Hablando SMB directamente, el contenedor es
uno normal y además el panel puede navegar el share para elegir carpeta.

Todas las rutas de esta API son relativas al share y con `/`, estilo POSIX; la
traducción a UNC queda dentro.
"""

from __future__ import annotations

import errno
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

import smbclient
import smbclient.path
import smbclient.shutil
from smbprotocol.exceptions import SMBAuthenticationError

from .i18n import tr

log = logging.getLogger(__name__)


class SmbError(RuntimeError):
    pass


class SmbNotFound(SmbError):
    """La ruta no existe. Es una respuesta del servidor, no una avería.

    Tiene tipo propio porque `missing_ok` debe distinguir "aquí no hay nada" de
    "no he podido preguntar": si un fallo de conexión se presenta como directorio
    vacío, un corte de red se convierte en vídeos que faltan sin que nadie se
    entere.
    """


class SmbLoginError(SmbError):
    """El servidor contesta, pero no con este usuario y contraseña."""


class SmbUnavailable(SmbError):
    """No se pudo hablar con el servidor: apagado, sin red, share desactivado.

    La diferencia importa porque la culpa no es del fichero pedido: repetirlo
    más tarde sí sirve, y contarlo como fallo suyo lo daría por perdido.
    """


# Errores de red del sistema operativo, y respuestas de Samba que significan que
# la sesión o el share no están, no que este fichero tenga algo malo.
_ERRNO_RED = {errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE,
              errno.EHOSTUNREACH, errno.EHOSTDOWN, errno.ENETUNREACH, errno.ENETDOWN,
              errno.ETIMEDOUT, errno.ENOTCONN}
_NTSTATUS_RED = {
    0xC00000CC,   # BAD_NETWORK_NAME: el share no existe o está desactivado
    0xC00000C9,   # NETWORK_NAME_DELETED: se cerró el share con la sesión abierta
    0xC0000203,   # USER_SESSION_DELETED
    0xC000035C,   # NETWORK_SESSION_EXPIRED
    0xC000006D,   # LOGON_FAILURE
    0xC00000B5,   # IO_TIMEOUT
    0xC000020C,   # CONNECTION_DISCONNECTED
    0xC000020D,   # CONNECTION_RESET
}

_NTSTATUS_LOGIN = {
    0xC000006D,   # LOGON_FAILURE
    0xC0000064,   # NO_SUCH_USER
    0xC000006A,   # WRONG_PASSWORD
    0xC000006E,   # ACCOUNT_RESTRICTION
    0xC0000072,   # ACCOUNT_DISABLED
}


@dataclass(frozen=True)
class SmbConfig:
    host: str
    share: str
    username: str
    password: str
    port: int = 445
    # "negotiate" deja que la librería elija; en un contenedor con bibliotecas de
    # Kerberos presentes eso puede acabar en GSSAPI y fallar contra un Samba
    # doméstico. Ver connect(): si negotiate falla, se reintenta con NTLM.
    auth_protocol: str = "negotiate"

    def __repr__(self) -> str:  # nunca filtrar la contraseña a un log
        return f"SmbConfig(host={self.host!r}, share={self.share!r}, username={self.username!r})"


@dataclass(frozen=True)
class Entry:
    name: str
    size: int
    mtime: float
    is_dir: bool


class SmbClient:
    """Acceso de solo lectura al share de Frigate.

    De solo lectura por decisión de diseño: quien borra en `/media/frigate/` es
    Frigate. Esta clase no expone ninguna operación de escritura sobre el origen.
    """

    def __init__(self, cfg: SmbConfig, *, retries: int = 3, backoff: float = 1.0):
        self.cfg = cfg
        self.retries = retries
        self.backoff = backoff
        self._connected = False
        # Arrancar con el servidor apagado no puede impedir el arranque: se
        # anota y la primera operación que salga abre la sesión.
        self.connect_pending = False

    # -- sesión ------------------------------------------------------------

    def connect(self) -> None:
        """Abre la sesión, cayendo a NTLM si la negociación no sale.

        En el contenedor Debian, `pyspnego` encuentra las bibliotecas de Kerberos
        y negocia GSSAPI, que contra un Samba doméstico falla con
        «No username or password was specified ... Unable to negotiate common
        mechanism». La misma configuración funciona en macOS, donde no están esas
        bibliotecas: es el entorno el que cambia el resultado, no el código. Por
        eso el repliegue es automático y no una opción que haya que descubrir.
        """
        intentos = [self.cfg.auth_protocol]
        if self.cfg.auth_protocol == "negotiate":
            intentos.append("ntlm")

        ultimo = None
        for protocolo in intentos:
            try:
                smbclient.register_session(
                    self.cfg.host,
                    username=self.cfg.username,
                    password=self.cfg.password,
                    port=self.cfg.port,
                    auth_protocol=protocolo,
                )
                self._connected = True
                self.connect_pending = False
                if protocolo != intentos[0]:
                    log.info("sesión SMB abierta con %s (la negociación no salió)", protocolo)
                else:
                    log.debug("sesión SMB abierta contra %s", self.cfg.host)
                return
            except Exception as e:  # noqa: BLE001 - la librería lanza de todo
                ultimo = e
                log.debug("SMB con %s falló: %s", protocolo, e)
        raise SmbUnavailable(tr("no se pudo conectar a {0}: {1}", self.cfg.host, ultimo)) from ultimo

    def check_login(self, cfg: SmbConfig, path: str = "") -> None:
        """Prueba otras credenciales, sin tocar la sesión en uso.

        Con su propia caché de conexiones: la librería reutiliza la sesión abierta
        si el usuario coincide, y daría por buena cualquier contraseña.
        """
        cache: dict = {}
        prueba = SmbClient(cfg)
        ultimo = None
        try:
            for protocolo in dict.fromkeys((cfg.auth_protocol, "ntlm")):
                try:
                    smbclient.register_session(
                        cfg.host, username=cfg.username, password=cfg.password,
                        port=cfg.port, auth_protocol=protocolo, connection_timeout=10,
                        connection_cache=cache)
                    break
                except Exception as e:  # noqa: BLE001
                    ultimo = e
            else:
                raise ultimo
            smbclient.listdir(prueba.unc(path), port=cfg.port, connection_cache=cache)
        except Exception as e:  # noqa: BLE001 - la librería lanza de todo
            if (isinstance(e, SMBAuthenticationError)
                    or (getattr(e, "status", 0) or 0) & 0xFFFFFFFF in _NTSTATUS_LOGIN):
                raise SmbLoginError(tr("el servidor rechazó ese usuario o contraseña")) from e
            if isinstance(e, OSError) and e.errno in (errno.EACCES, errno.ENOENT):
                raise SmbLoginError(tr("ese usuario no puede leer la carpeta de Frigate")) from e
            raise SmbUnavailable(tr("no se pudo conectar a {0}: {1}", cfg.host, e)) from e
        finally:
            try:
                smbclient.delete_session(cfg.host, port=cfg.port, connection_cache=cache,
                                         timeout=5)
            except Exception:  # noqa: BLE001
                log.debug("fallo al cerrar la sesión de prueba", exc_info=True)

    def set_login(self, cfg: SmbConfig) -> None:
        """Pasa a usar otras credenciales. Lo que esté a medias se reintenta solo."""
        self.cfg = cfg
        self._connected = True          # aunque no lo sepamos, puede haber una abierta
        self.close()
        self.connect_pending = True

    def ping(self, path: str = "") -> None:
        """Comprueba que el share contesta. Un solo intento y sin ruido en el log.

        La usa la vigilancia, que ya pregunta cada minuto: reintentar aquí solo
        retrasaría la respuesta y llenaría el log durante una caída larga.
        """
        try:
            if self.connect_pending:
                self.connect()
            smbclient.listdir(self.unc(path))
        except Exception as e:  # noqa: BLE001
            if self._es_de_autenticacion(e):
                self._connected, self.connect_pending = False, True
            if isinstance(e, SmbError):
                raise
            raise SmbUnavailable(str(e)) from e

    def close(self) -> None:
        if self._connected:
            try:
                smbclient.delete_session(self.cfg.host, port=self.cfg.port)
            except Exception:  # noqa: BLE001 - cerrar nunca debe romper nada
                log.debug("fallo al cerrar la sesión SMB", exc_info=True)
            self._connected = False

    def __enter__(self) -> "SmbClient":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- rutas -------------------------------------------------------------

    def unc(self, path: str = "") -> str:
        """Ruta UNC a partir de una relativa al share.

        Se rechaza cualquier `..` en vez de normalizarlo. En la práctica el
        propio SMB confina al share —comprobado: `frigate/../../..` devuelve la
        raíz del share, no el disco del servidor—, pero eso es una garantía del
        servidor, no nuestra, y esto no cuesta nada.
        """
        partes = [t for t in path.replace("\\", "/").split("/") if t not in ("", ".")]
        if any(t == ".." for t in partes):
            raise SmbError(tr("ruta no permitida: {0!r}", path))
        base = rf"\\{self.cfg.host}\{self.cfg.share}"
        return rf"{base}\{chr(92).join(partes)}" if partes else base

    # -- operaciones -------------------------------------------------------

    @staticmethod
    def _es_de_autenticacion(e: Exception) -> bool:
        """¿El fallo es de sesión, no de la operación?

        `smbprotocol` reconecta por su cuenta cuando la sesión caduca, pero al
        hacerlo vuelve a negociar desde cero y acaba intentando Kerberos, que
        aquí no existe: falla con «No username or password was specified …
        Unable to negotiate common mechanism». Visto en el explorador del panel
        mientras el archivado seguía funcionando con su sesión aún viva.
        """
        t = str(e)
        return ("authenticate" in t.lower() or "Spnego" in t
                or "No username or password" in t)

    @staticmethod
    def _es_de_conexion(e: Exception | None) -> bool:
        """¿Falló el camino, y no el fichero?

        Con respuesta del servidor (`ntstatus`) manda el código. Sin ella, un
        `OSError` de disco local —no cabe, solo lectura— tampoco es de red; el
        resto de lo que lanza la librería sin respuesta sí lo es.
        """
        if isinstance(e, SmbError):
            return isinstance(e, SmbUnavailable)
        status = getattr(e, "ntstatus", None)
        if status is not None:
            return (status & 0xFFFFFFFF) in _NTSTATUS_RED
        if isinstance(e, (ConnectionError, TimeoutError)):
            return True
        if isinstance(e, OSError):
            return e.errno is None or e.errno in _ERRNO_RED
        return True

    def _retry(self, what: str, fn, *a, **kw):
        """Reintenta con espera creciente.

        Un share doméstico se cae, se duerme o tarda; que un listado falle una vez
        no debe tumbar el ciclo entero.
        """
        last = None
        for intento in range(1, self.retries + 1):
            try:
                if self.connect_pending:
                    self.connect()
                return fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                # "No existe" es una respuesta, no un fallo de red: reintentarla
                # gastaría el backoff entero por cada hora sin grabación.
                if isinstance(e, OSError) and e.errno == errno.ENOENT:
                    raise SmbNotFound(tr("{0}: no existe", what)) from e
                last = e
                if self._es_de_autenticacion(e):
                    # Rehacer la sesión nosotros, que sí sabemos con qué
                    # protocolo funciona este servidor.
                    log.info("la sesión SMB caducó; reconectando")
                    self._connected = False
                    try:
                        self.connect()
                        continue          # sin esperar: no es un problema de red
                    except SmbError as e2:
                        last = e2
                if intento < self.retries:
                    espera = self.backoff * (2 ** (intento - 1))
                    log.warning("%s falló (intento %d/%d): %s; reintento en %.1fs",
                                what, intento, self.retries, e, espera)
                    time.sleep(espera)
        clase = SmbUnavailable if self._es_de_conexion(last) else SmbError
        raise clase(tr("{0} falló tras {1} intentos: {2}", what, self.retries, last)) from last

    def listdir(self, path: str = "", *, missing_ok: bool = False) -> list[str]:
        try:
            return self._retry(f"listdir({path})", smbclient.listdir, self.unc(path))
        except SmbNotFound:
            if missing_ok:
                return []
            raise

    def exists(self, path: str) -> bool:
        try:
            return bool(self._retry(f"exists({path})", smbclient.path.exists, self.unc(path)))
        except SmbNotFound:
            return False

    def scandir(self, path: str = "", *, missing_ok: bool = False) -> list[Entry]:
        """Listado con metadatos, en una sola pasada.

        Sobre SMB cada `stat` es un viaje de ida y vuelta, así que pedir nombre y
        metadatos por separado multiplica la latencia por el número de ficheros.
        """
        def _do() -> list[Entry]:
            out = []
            for e in smbclient.scandir(self.unc(path)):
                try:
                    st = e.stat()
                    out.append(Entry(e.name, st.st_size, st.st_mtime, e.is_dir()))
                except Exception:  # noqa: BLE001 - una entrada ilegible no anula el listado
                    log.debug("no se pudo leer la entrada %r", e.name, exc_info=True)
            return out
        try:
            return self._retry(f"scandir({path})", _do)
        except SmbNotFound:
            if missing_ok:
                return []
            raise

    def stat(self, path: str) -> Entry:
        def _do() -> Entry:
            st = smbclient.stat(self.unc(path))
            return Entry(path.rsplit("/", 1)[-1], st.st_size, st.st_mtime,
                         bool(st.st_file_attributes & 0x10))
        return self._retry(f"stat({path})", _do)

    @contextmanager
    def open(self, path: str) -> Iterator:
        f = self._retry(f"open({path})", smbclient.open_file, self.unc(path), mode="rb",
                        share_access="rwd")
        try:
            yield f
        finally:
            f.close()

    def download(self, remote: str, local: str, *, chunk: int = 1 << 20) -> int:
        """Trae un fichero a disco local. Devuelve los bytes escritos.

        Se escribe a `.part` y se renombra al final: un corte a mitad no puede
        dejar un fichero truncado con aspecto de válido.
        """
        import os

        tmp = f"{local}.part"
        os.makedirs(os.path.dirname(local) or ".", exist_ok=True)

        def _do() -> int:
            total = 0
            # Sin `share_access` la apertura es exclusiva, y dos eventos que se
            # solapan comparten segmentos: los propios trabajadores se echaban
            # unos a otros con «being used by another process».
            with smbclient.open_file(self.unc(remote), mode="rb",
                                     share_access="rwd") as src, open(tmp, "wb") as dst:
                while True:
                    buf = src.read(chunk)
                    if not buf:
                        break
                    dst.write(buf)
                    total += len(buf)
            return total

        try:
            n = self._retry(f"download({remote})", _do)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        os.replace(tmp, local)
        return n
