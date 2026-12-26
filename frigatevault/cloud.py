"""Lo que la cola de subida necesita de una nube, sea cual sea.

`cloud_sync.py` decide qué se sube, cuándo se reintenta y qué vence; no sabe
hablar con ningún servicio. Cada servicio es un `CloudClient` que traduce sus
errores a los de aquí, porque de cuál sea depende todo lo demás: si es culpa del
fichero gasta un intento, y si no, se para la cola entera y se espera.
"""

from __future__ import annotations

import time

from .i18n import tr

# Cómo se guarda cada servicio en la base y cómo se le nombra.
TITLES = {"dropbox": "Dropbox"}


class CloudError(RuntimeError):
    """El servicio no aceptó este fichero. Gasta uno de sus intentos."""


class CloudAuthError(CloudError):
    """Hay que volver a autorizar o arreglar permisos: reintentar no lo arregla."""


class CloudNetworkError(CloudError):
    """No se llegó a hablar con el servicio, o la avería es suya: reintentar sí
    lo arregla, y el fichero no tiene la culpa."""


class CloudFull(CloudError):
    """No cabe nada más. Afecta a la cola entera, no a este fichero."""


class RateLimited(CloudError):
    def __init__(self, retry_after: float):
        super().__init__(f"pide esperar {retry_after:.0f}s")
        self.retry_after = retry_after


class CloudClient:
    """Un servicio de almacenamiento. Lo usan varios hilos a la vez."""

    kind = ""                   # como se guarda en `files.cloud`
    MAX_LOTE = 1000             # cuántos ficheros admite un borrado
    # Trozo del error con que dice que no da abasto. No es un fallo del fichero:
    # se repite más tarde.
    BUSY = ""

    configured: bool = False    # autorizado y listo para subir
    account_name: str = ""

    @property
    def title(self) -> str:
        return TITLES[self.kind]

    def is_busy(self, error: str) -> bool:
        return bool(self.BUSY) and self.BUSY in error

    def upload(self, local_path: str, remote_path: str) -> object:
        """Sube un fichero, pisando el que hubiera: así un reintento no duplica."""
        raise NotImplementedError

    def delete_start(self, paths: list[str]) -> tuple[str, list[str] | None]:
        """Pide borrar un lote. `(trabajo, None)` si sigue en marcha, o
        `("", errores)` si ya acabó, con "" para cada uno que se borró. Que un
        fichero ya no esté cuenta como borrado."""
        raise NotImplementedError

    def delete_check(self, job: str, n: int) -> list[str] | None:
        """Cómo va un lote de `n`: None si sigue; si acabó, como `delete_start`."""
        raise NotImplementedError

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
                raise CloudNetworkError(tr("{0} no terminó de borrar a tiempo", self.title))
            time.sleep(espera)
            espera = min(espera * 1.5, 5.0)
            out = self.delete_check(job, len(paths))
        return out

    def space_usage(self) -> dict | None:
        """`{"used", "allocated"}`, o None si el servicio no lo dice."""
        return None

    def close(self) -> None:
        pass
