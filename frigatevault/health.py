"""El estado general: ok, advertencia o problema, y por qué.

Un solo sitio decide, y de aquí beben los sensores de Home Assistant, los avisos
y el panel. Antes lo decidían dos funciones por separado y no coincidían: el
servicio estuvo 63 horas sin recibir un evento y el aviso saltó, pero el sensor
de Home Assistant no lo contaba entre sus motivos. Y al revés: un único vídeo
perdido el 14 de octubre tuvo el sensor en «problema» más de dos meses, tapando
justo esas dos caídas largas.

La separación es esta:

* **advertencia** — se perdieron pocos vídeos sueltos y todo lo demás funciona;
* **problema**    — falla algo que afecta al conjunto, o los vídeos perdidos son
  tantos (o tan seguidos) que ya no son casos sueltos.

Aquí no se consulta nada: entra un diccionario con los hechos y sale el
veredicto. Así las pruebas pueden montar cualquier avería sin provocarla.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

OK, WARNING, PROBLEM, STARTING = "ok", "advertencia", "problema", "arrancando"

MINUTO = 60.0
HORA = 3600.0

# Un corte de unos segundos se arregla solo y no merece encender nada: MQTT se
# reconecta en segundos y el share se despereza al primer intento.
GRACE = 5 * MINUTO
GRACE_DROPBOX = 15 * MINUTO      # sale a internet: parpadea más
QUIET_HOURS = 3.0                # en 107 días solo hubo seis silencios mayores
MIN_UPTIME_QUIET = 30 * MINUTO
MIN_FREE = 0.05                  # del disco de verdad, no del tope configurado
QUEUE_ALARM = 200                # ficheros esperando a Dropbox

# Home Assistant rechaza estados de más de 255 caracteres.
MAX_REASON = 250


@dataclass
class Thresholds:
    """Cuándo unos vídeos perdidos dejan de ser casos sueltos."""

    many: int = 10             # sin revisar, en total
    percent: float = 1.0       # de los eventos de las últimas 24 h…
    percent_min: int = 3       # …pero nunca por menos de estos
    burst: int = 3             # seguidos, aunque sean pocos
    burst_minutes: float = 60.0

    @classmethod
    def from_dict(cls, d: dict | None) -> "Thresholds":
        d = d or {}
        base = cls()
        return cls(many=max(1, int(d.get("many", base.many))),
                   percent=max(0.0, float(d.get("percent", base.percent))),
                   percent_min=max(1, int(d.get("percent_min", base.percent_min))),
                   burst=max(1, int(d.get("burst", base.burst))),
                   burst_minutes=max(1.0, float(d.get("burst_minutes", base.burst_minutes))))

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Issue:
    key: str
    level: str          # WARNING | PROBLEM
    short: str          # para el motivo, en pocas palabras
    title: str
    detail: str


@dataclass
class Health:
    state: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def reason(self) -> str:
        if self.state == STARTING:
            return "arrancando"
        if not self.issues:
            return "todo en orden"
        texto = "; ".join(i.short for i in self.issues)
        return texto if len(texto) <= MAX_REASON else texto[:MAX_REASON - 1] + "…"

    def as_dict(self) -> dict:
        return {"state": self.state, "reason": self.reason,
                "issues": [asdict(i) for i in self.issues]}


def _hace(segundos: float) -> str:
    if segundos >= 2 * HORA:
        return f"{segundos / HORA:.0f} h"
    return f"{max(1, segundos / MINUTO):.0f} min"


def _videos(n: int) -> str:
    return "1 vídeo" if n == 1 else f"{n} vídeos"


def _infrastructure(st: dict, now: float) -> list[Issue]:
    """Lo que afecta a todo: conexiones, permisos, disco y colas."""
    m = st.get("mqtt") or {}
    share = st.get("share") or {}
    nas = st.get("nas") or {}
    d = st.get("dropbox") or {}
    c = st.get("counters") or {}
    out: list[Issue] = []

    def caido(desde, margen=GRACE):
        return bool(desde) and now - desde >= margen

    # -- Frigate: el broker, el propio Frigate y su carpeta de grabaciones
    if not m.get("connected") and caido(m.get("down_since")) and m.get("rejected"):
        # Aparte de «no responde» porque el arreglo es otro: esperar no sirve.
        out.append(Issue("mqtt", PROBLEM, "MQTT rechaza el usuario o la contraseña",
                         "MQTT rechaza las credenciales",
                         f"El broker de Frigate está vivo pero no deja entrar "
                         f"({m['rejected']}) desde hace {_hace(now - m['down_since'])}. "
                         f"Hay que corregir el usuario o la contraseña en config.json."))
    elif not m.get("connected") and caido(m.get("down_since")):
        out.append(Issue("mqtt", PROBLEM, "sin conexión con Frigate (MQTT)",
                         "Sin conexión con Frigate",
                         f"El broker MQTT no responde desde hace "
                         f"{_hace(now - m['down_since'])}: no se está enterando de "
                         f"ningún evento nuevo."))
    elif caido(m.get("frigate_offline_since")):
        out.append(Issue("frigate", PROBLEM, "Frigate está parado",
                         "Frigate está parado",
                         f"El broker responde, pero Frigate se anuncia como "
                         f"desconectado desde hace "
                         f"{_hace(now - m['frigate_offline_since'])}."))
    if caido(share.get("down_since")):
        out.append(Issue("share", PROBLEM, "no se puede leer la carpeta de Frigate",
                         "La carpeta de Frigate no responde",
                         f"Hace {_hace(now - share['down_since'])} que no se puede leer: "
                         f"{share.get('error') or 'sin respuesta'}. Los vídeos quedan "
                         f"en espera, sin gastar intentos."))

    # -- NAS
    if caido(nas.get("down_since")):
        out.append(Issue("nas", PROBLEM, "no se puede escribir en el NAS",
                         "El NAS no está disponible",
                         f"Hace {_hace(now - nas['down_since'])} que no se puede escribir "
                         f"en el archivo: {nas.get('error') or 'sin respuesta'}."))
    total = nas.get("total") or 0
    if total and nas.get("free", total) / total < MIN_FREE:
        out.append(Issue("espacio", PROBLEM, "disco del NAS casi lleno",
                         "Queda poco disco en el NAS",
                         f"Libre {100 * nas['free'] / total:.1f} % del disco. No es el tope "
                         f"configurado, que se purga solo: es el disco entero."))

    purga = st.get("last_purge") or {}
    if purga.get("errors") and not purga.get("deleted") and not purga.get("dry_run"):
        out.append(Issue("purga", PROBLEM, "la purga no consigue borrar",
                         "La purga no consigue borrar",
                         f"El archivo seguirá creciendo: {purga['errors'][0]}"))

    # -- Dropbox
    if d.get("needs_authorization"):
        out.append(Issue("dropbox_auth", PROBLEM, "Dropbox necesita autorización",
                         "Dropbox necesita autorización",
                         d.get("last_error") or "La copia fuera de casa está parada."))
    if d.get("full_since"):
        out.append(Issue("dropbox_lleno", PROBLEM, "Dropbox está lleno",
                         "No queda espacio en Dropbox",
                         "La cola espera intacta; libera espacio o baja la retención."))
    # Sin nada esperando, un corte viejo no dice nada: nadie lo ha vuelto a probar.
    if d.get("pending") and caido(d.get("down_since"), GRACE_DROPBOX):
        out.append(Issue("dropbox_red", PROBLEM, "Dropbox no responde",
                         "Dropbox no responde",
                         f"Hace {_hace(now - d['down_since'])} que no se consigue subir "
                         f"nada. La cola espera intacta."))
    cola = d.get("queue_growth") or {}
    if (d.get("pending") or 0) > QUEUE_ALARM and cola.get("growing"):
        out.append(Issue("dropbox_cola", PROBLEM,
                         f"la cola de Dropbox crece ({d['pending']})",
                         "La cola de Dropbox crece",
                         f"Hay {d['pending']} ficheros esperando y hace una hora había "
                         f"{cola.get('before', 0)}: entran más de los que salen."))

    # -- el propio archivado
    if c.get("last_dropped_at") and now - c["last_dropped_at"] < HORA:
        out.append(Issue("cola_llena", PROBLEM, "la cola de archivado se desborda",
                         "La cola de archivado se desborda",
                         f"{c.get('dropped', 0)} evento(s) no cupieron en la cola y se "
                         f"dejaron para después. El archivado no da abasto: aprieta los "
                         f"filtros o sube los trabajadores."))

    # El aviso que más importa: parecer sano sin estar archivando. Si el broker o
    # el share ya están señalados, esto sería repetir la misma avería.
    ultimo = st.get("last_archived_at") or 0
    ya_dicho = {i.key for i in out} & {"mqtt", "frigate", "share", "nas"}
    if (ultimo and not ya_dicho and m.get("connected")
            and (st.get("uptime") or 0) >= MIN_UPTIME_QUIET
            and now - ultimo > QUIET_HOURS * HORA):
        out.append(Issue("sin_archivar", PROBLEM,
                         f"no se archiva nada desde hace {_hace(now - ultimo)}",
                         "No se archiva nada desde hace horas",
                         f"El último evento archivado es de hace {_hace(now - ultimo)}. "
                         f"Nada ha dado error, así que conviene mirar si Frigate está "
                         f"detectando."))
    return out


def _videos_perdidos(st: dict, th: Thresholds) -> list[Issue]:
    f = st.get("failures") or {}
    n = f.get("unreviewed") or 0
    if not n:
        return []

    motivos = []
    if n >= th.many:
        motivos.append(f"{_videos(n)} sin sincronizar (límite {th.many})")
    seguidos = f.get("burst") or 0
    if seguidos >= th.burst:
        motivos.append(f"{_videos(seguidos)} fallidos en {th.burst_minutes:.0f} min")
    dia, eventos = f.get("last_day") or 0, f.get("events_last_day") or 0
    if eventos and dia >= th.percent_min and 100.0 * dia / eventos >= th.percent:
        motivos.append(f"falla el {100.0 * dia / eventos:.1f} % de lo de hoy")

    resto = ("Están en la lista de fallidos, con su motivo: se pueden reintentar o "
             "marcar como revisados.")
    if motivos:
        return [Issue("videos_fallidos", PROBLEM, "; ".join(motivos),
                      f"{_videos(n)} sin sincronizar",
                      f"{motivos[0][0].upper()}{motivos[0][1:]}. {resto}")]

    corto = f"{_videos(n)} sin sincronizar"
    u = f.get("latest") or {}
    if n == 1 and u:
        cuando = time.strftime("%d/%m %H:%M", time.localtime(u.get("event_time") or 0))
        destino = "Dropbox" if u.get("dest") == "dropbox" else "NAS"
        corto += f" ({destino}): {u.get('camera')}, {cuando}"
    return [Issue("videos_fallidos", WARNING, corto, f"{_videos(n)} sin sincronizar",
                  f"Agotaron los reintentos; el resto funciona. {resto}")]


def evaluate(status: dict, thresholds: Thresholds | None = None,
             *, now: float | None = None) -> Health:
    # `or` no vale: un `now` de 0 es falso y se acabaría usando la hora actual.
    now = time.time() if now is None else now
    issues = _infrastructure(status, now) + _videos_perdidos(status, thresholds or Thresholds())
    issues.sort(key=lambda i: i.level != PROBLEM)      # lo grave, primero
    if any(i.level == PROBLEM for i in issues):
        estado = PROBLEM
    elif issues:
        estado = WARNING
    elif not status.get("uptime"):
        estado = STARTING
    else:
        estado = OK
    return Health(estado, issues)
