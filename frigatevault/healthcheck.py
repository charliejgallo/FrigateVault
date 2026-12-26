"""Comprobación de salud del contenedor.

Un panel que responde mientras MQTT lleva horas caído no está sano, solo vivo:
por eso no basta con que el HTTP conteste. Se mira también la cola, porque un
archivado que no da abasto acaba descartando eventos en silencio.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

# `/healthz` es público a propósito: el healthcheck del contenedor no puede
# tener credenciales, y ese endpoint no revela nada del archivo.
URL = os.environ.get("FV_HEALTH_URL", "http://127.0.0.1:8723/healthz")
MAX_QUEUE = int(os.environ.get("FV_HEALTH_MAX_QUEUE", "400"))


def main() -> int:
    try:
        with urllib.request.urlopen(URL, timeout=8) as r:
            s = json.load(r)
    except Exception as e:  # noqa: BLE001
        print(f"no responde: {e}", file=sys.stderr)
        return 1

    if not s.get("ok"):
        print("MQTT desconectado", file=sys.stderr)
        return 1
    if s.get("queue", 0) > MAX_QUEUE:
        print(f"cola desbordada: {s['queue']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
