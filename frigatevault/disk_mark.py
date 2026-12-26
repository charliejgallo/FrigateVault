"""¿Es este el disco del archivo, o una carpeta vacía con su mismo nombre?

Si el NAS arranca sin el disco grande montado, Docker crea la carpeta que falta en
el disco del sistema y todo parece funcionar: se escribiría ahí hasta llenarlo, y
lo de siempre parecería borrado. Es el mismo problema que dio origen a esta
aplicación, del otro lado.

Se deja un fichero con un identificador en el disco y se recuerda cuál es. Si no
está, no se escribe, no se borra y se avisa.
"""

from __future__ import annotations

import os
import threading
import uuid

from .db import Store
from .i18n import tr

NOMBRE = ".frigatevault-disk"


class WrongDisk(OSError):
    pass


class DiskMark:
    CLAVE = "disk_mark"

    def __init__(self, store: Store, path: str):
        self.store, self.path = store, path
        self._lock = threading.Lock()
        self.wrong = False          # lo que dijo la última comprobación

    @property
    def _fichero(self) -> str:
        return os.path.join(self.path, NOMBRE)

    def _leer(self) -> str:
        try:
            with open(self._fichero, encoding="utf-8") as f:
                return f.readline().strip()
        except FileNotFoundError:
            return ""

    def check(self) -> None:
        """No dice nada si es el disco de siempre; si no, lanza."""
        if not os.path.isdir(self.path):
            raise OSError(tr("no existe {0}", self.path))
        with self._lock:
            esperada, hay = self.store.get_state(self.CLAVE), self._leer()
            if esperada and esperada == hay:
                self.wrong = False
                return
            if not esperada and (hay or self._conocido()):
                # Primera vez, o base nueva sobre un archivo que ya existía.
                self._guardar(hay)
                return
            self.wrong = True
        raise WrongDisk(tr(
            "la carpeta del archivo no es la de siempre. Comprueba que el disco esté "
            "montado y reinicia FrigateVault"))

    def _conocido(self) -> bool:
        """Sin marca todavía: vale si está vacío el registro, o si alguno de los
        últimos ficheros sigue ahí."""
        rutas = self.store.latest_files(20)
        return not rutas or any(os.path.exists(os.path.join(self.path, r)) for r in rutas)

    def _guardar(self, marca: str = "") -> None:
        if not marca:
            marca = uuid.uuid4().hex
            tmp = f"{self._fichero}.part"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(f"{marca}\nFrigateVault uses this file to recognise its disk. "
                        "Do not delete it.\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._fichero)
        self.store.set_state(self.CLAVE, marca)
        self.wrong = False

    def ok(self) -> bool:
        try:
            self.check()
            return True
        except OSError:
            return False

    def accept(self) -> None:
        """El usuario confirma que este es el disco: se cambió a propósito."""
        if not os.path.isdir(self.path):
            raise OSError(tr("no existe {0}", self.path))
        with self._lock:
            self._guardar(self._leer())
