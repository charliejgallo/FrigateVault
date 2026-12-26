"""Lectura de la base de datos de Frigate, a través de la red y sin copiarla.

MQTT no repite lo que pasó mientras no escuchábamos. Frigate sí lo tiene apuntado,
en su propia base, que como app de Home Assistant queda dentro de un share de Samba.

Pesa varios gigas, así que no se descarga: SQLite pide las páginas que necesita y
aquí se le dan leyéndolas por SMB. Se abre como inmutable, sin cerrojos ni
escrituras: Frigate no se entera. A cambio no se ve lo que aún está en su WAL (los
últimos minutos), que de todos modos es lo que acaba de llegar por MQTT.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections import OrderedDict
from typing import Callable

import apsw

from .i18n import tr
from .mqtt import Event
from .smb import SmbError

log = logging.getLogger(__name__)

# Dónde la deja cada versión: las apps de Home Assistant tienen su carpeta en
# `app_configs` (antes `addon_configs`); Frigate antiguo usaba `config` o `media`.
SHARES_DE_APPS = ("app_configs", "addon_configs")
FICHERO = "frigate.db"

_n = itertools.count()


class FrigateDbError(RuntimeError):
    pass


class _Fichero:
    """Un fichero remoto visto por SQLite: solo leer, y a bloques.

    SQLite lee de 4 KiB en 4 KiB y cada lectura es un viaje por la red. Las filas
    vecinas en el tiempo están juntas en el disco, así que un bloque grande sirve
    para muchas.
    """

    BLOQUE = 64 * 1024
    BLOQUES = 512               # 32 MiB como mucho en memoria

    def __init__(self, f):
        self.f = f
        self.f.seek(0, 2)
        self.tam = self.f.tell()
        self.cache: OrderedDict[int, bytes] = OrderedDict()

    def _bloque(self, i: int) -> bytes:
        b = self.cache.get(i)
        if b is None:
            self.f.seek(i * self.BLOQUE)
            b = self.f.read(self.BLOQUE)
            self.cache[i] = b
            if len(self.cache) > self.BLOQUES:
                self.cache.popitem(last=False)
        else:
            self.cache.move_to_end(i)
        return b

    def xRead(self, n: int, offset: int) -> bytes:
        out = b""
        while len(out) < n:
            i, dentro = divmod(offset + len(out), self.BLOQUE)
            trozo = self._bloque(i)[dentro:dentro + n - len(out)]
            if not trozo:
                break
            out += trozo
        return out

    def xFileSize(self) -> int:
        return self.tam

    def xClose(self) -> None:
        pass                    # lo cierra quien lo abrió

    def xSectorSize(self) -> int:
        return 4096

    def xDeviceCharacteristics(self) -> int:
        return apsw.SQLITE_IOCAP_IMMUTABLE

    def xFileControl(self, op: int, ptr: int) -> bool:
        return False

    def xCheckReservedLock(self) -> bool:
        return False

    def xLock(self, nivel: int) -> None:
        pass

    def xUnlock(self, nivel: int) -> None:
        pass

    def _no(self, *a):
        raise apsw.ReadOnlyError("solo lectura")

    xWrite = xTruncate = xSync = _no


class _Vfs(apsw.VFS):
    def __init__(self, nombre: str, fichero: _Fichero):
        self.nombre, self.fichero = nombre, fichero
        super().__init__(nombre, "")

    def xOpen(self, name, flags):
        flags[1] = flags[0]
        return self.fichero

    def xAccess(self, path, flags) -> bool:
        return False

    def xFullPathname(self, name: str) -> str:
        return name

    def xDelete(self, name, syncdir) -> None:
        raise apsw.ReadOnlyError("solo lectura")


class FrigateDb:
    """`abrir_share(nombre)` da un cliente de solo lectura de ese share."""

    def __init__(self, abrir_share: Callable[[str], object], *, share: str = "media",
                 root: str = "frigate", path: str = ""):
        self._abrir = abrir_share
        self.share, self.root = share, root
        self.path = path.strip("/")     # «share/ruta», si no está donde siempre
        self._donde: tuple[str, str] | None = None

    def find(self) -> tuple[str, str]:
        """`(share, ruta)` de la base. Si hay varias, la que se está usando."""
        if self.path:
            share, _, ruta = self.path.partition("/")
            return share, ruta
        if self._donde:
            return self._donde
        vistas, error = [], None
        candidatas = [("config", FICHERO), (self.share, f"{self.root}/{FICHERO}")]
        for share in SHARES_DE_APPS:
            try:
                candidatas += [(share, f"{d}/{FICHERO}") for d in self._abrir(share).listdir()
                               if "frigate" in d.lower()]
            except SmbError as e:
                error = e
                continue
            break                       # los dos nombres son la misma carpeta
        for share, ruta in candidatas:
            try:
                e = self._abrir(share).stat(ruta)
            except SmbError:
                continue
            if e.size:
                vistas.append((e.mtime, share, ruta))
        if not vistas:
            log.info("no se encuentra la base de Frigate: %s", error or "no está")
            raise FrigateDbError(tr(
                "No se encuentra la base de datos de Frigate. Activa «app_configs» "
                "(o «addon_configs») en los ajustes de la app Samba share de Home "
                "Assistant."))
        _, share, ruta = max(vistas)
        self._donde = (share, ruta)
        return self._donde

    def events(self, since: float, until: float) -> list[Event]:
        """Los eventos ya cerrados que empezaron en ese intervalo."""
        share, ruta = self.find()
        try:
            try:
                return self._leer(share, ruta, since, until)
            except apsw.CorruptError:
                # Frigate escribió mientras se leía: a la segunda se ve entero.
                return self._leer(share, ruta, since, until)
        except (apsw.Error, SmbError, OSError) as e:
            self._donde = None
            raise FrigateDbError(tr("No se pudo leer la base de datos de Frigate: {0}",
                                    e)) from e

    def _leer(self, share: str, ruta: str, since: float, until: float) -> list[Event]:
        with self._abrir(share).open(ruta) as f:
            vfs = _Vfs(f"frigate-{next(_n)}", _Fichero(f))
            con = apsw.Connection(
                "file:/frigate.db?immutable=1",
                flags=apsw.SQLITE_OPEN_READONLY | apsw.SQLITE_OPEN_URI, vfs=vfs.nombre)
            try:
                con.execute("PRAGMA temp_store=MEMORY")
                return [_evento(r) for r in con.execute(
                    "SELECT id, camera, label, start_time, end_time, top_score, data,"
                    "       has_snapshot, has_clip"
                    "  FROM event"
                    " WHERE start_time >= ? AND start_time < ? AND end_time IS NOT NULL"
                    "   AND COALESCE(false_positive, 0) = 0"
                    " ORDER BY start_time", (since, until))]
            finally:
                con.close()
                vfs.unregister()


def _evento(r) -> Event:
    eid, camara, etiqueta, inicio, fin, score, data, snapshot, clip = r
    if score is None:           # desde la 0.13 va dentro de `data`
        try:
            score = json.loads(data or "{}").get("top_score")
        except (ValueError, AttributeError):
            score = None
    return Event(eid, camara, etiqueta or "", float(inicio), float(fin),
                 float(score or 0.0), bool(snapshot), bool(clip))
