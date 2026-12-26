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

from .cloud import TITLES
from .i18n import N_, tr

OK = "ok"
WARNING, PROBLEM, STARTING = N_("advertencia"), N_("problema"), N_("arrancando")

MINUTO = 60.0
HORA = 3600.0

# Un corte de unos segundos se arregla solo y no merece encender nada: MQTT se
# reconecta en segundos y el share se despereza al primer intento.
GRACE = 5 * MINUTO
GRACE_CLOUD = 15 * MINUTO      # sale a internet: parpadea más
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
            return tr("arrancando")
        if not self.issues:
            return tr("todo en orden")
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
    return tr("1 vídeo") if n == 1 else tr("{0} vídeos", n)


def _infrastructure(st: dict, now: float) -> list[Issue]:
    """Lo que afecta a todo: conexiones, permisos, disco y colas."""
    m = st.get("mqtt") or {}
    share = st.get("share") or {}
    nas = st.get("nas") or {}
    d = st.get("cloud") or {}
    nube = d.get("title") or TITLES["dropbox"]
    c = st.get("counters") or {}
    out: list[Issue] = []

    def caido(desde, margen=GRACE):
        return bool(desde) and now - desde >= margen

    # -- Frigate: el broker, el propio Frigate y su carpeta de grabaciones
    if not m.get("connected") and caido(m.get("down_since")) and m.get("rejected"):
        # Aparte de «no responde» porque el arreglo es otro: esperar no sirve.
        out.append(Issue("mqtt", PROBLEM, tr("MQTT rechaza el usuario o la contraseña"),
                         tr("MQTT rechaza las credenciales"),
                         tr("El broker de Frigate está vivo pero no deja entrar ({0}) "
                            "desde hace {1}. Hay que corregir el usuario o la contraseña "
                            "en config.json.",
                            m['rejected'], _hace(now - m['down_since']))))
    elif not m.get("connected") and caido(m.get("down_since")):
        out.append(Issue("mqtt", PROBLEM, tr("sin conexión con Frigate (MQTT)"),
                         tr("Sin conexión con Frigate"),
                         tr("El broker MQTT no responde desde hace {0}: no se está "
                            "enterando de ningún evento nuevo.",
                            _hace(now - m['down_since']))))
    elif caido(m.get("frigate_offline_since")):
        out.append(Issue("frigate", PROBLEM, tr("Frigate está parado"),
                         tr("Frigate está parado"),
                         tr("El broker responde, pero Frigate se anuncia como desconectado "
                            "desde hace {0}.",
                            _hace(now - m['frigate_offline_since']))))
    if caido(share.get("down_since")):
        out.append(Issue("share", PROBLEM, tr("no se puede leer la carpeta de Frigate"),
                         tr("La carpeta de Frigate no responde"),
                         tr("Hace {0} que no se puede leer: {1}. Los vídeos quedan en "
                            "espera, sin gastar intentos.",
                            _hace(now - share['down_since']), share.get('error') or tr("sin respuesta"))))

    # -- NAS
    if caido(nas.get("down_since")):
        out.append(Issue("nas", PROBLEM, tr("no se puede escribir en el NAS"),
                         tr("El NAS no está disponible"),
                         tr("Hace {0} que no se puede escribir en el archivo: {1}.",
                            _hace(now - nas['down_since']), nas.get('error') or tr("sin respuesta"))))
    total = nas.get("total") or 0
    if total and nas.get("free", total) / total < MIN_FREE:
        out.append(Issue("espacio", PROBLEM, tr("disco del NAS casi lleno"),
                         tr("Queda poco disco en el NAS"),
                         tr("Libre {0:.1f} % del disco. No es el tope configurado, que se "
                            "purga solo: es el disco entero.",
                            100 * nas['free'] / total)))

    purga = st.get("last_purge") or {}
    if purga.get("errors") and not purga.get("deleted") and not purga.get("dry_run"):
        out.append(Issue("purga", PROBLEM, tr("la purga no consigue borrar"),
                         tr("La purga no consigue borrar"),
                         tr("El archivo seguirá creciendo: {0}", purga['errors'][0])))

    # -- la nube. Las claves dicen «dropbox» desde el principio y así se quedan:
    # con otras, un aviso ya enviado a Home Assistant no se retiraría nunca.
    if d.get("needs_authorization"):
        out.append(Issue("dropbox_auth", PROBLEM, tr("{0} necesita autorización", nube),
                         tr("{0} necesita autorización", nube),
                         d.get("last_error") or tr("La copia fuera de casa está parada.")))
    if d.get("full_since"):
        out.append(Issue("dropbox_lleno", PROBLEM, tr("{0} está lleno", nube),
                         tr("No queda espacio en {0}", nube),
                         tr("La cola espera intacta; libera espacio o baja la retención.")))
    # Sin nada esperando, un corte viejo no dice nada: nadie lo ha vuelto a probar.
    if d.get("pending") and caido(d.get("down_since"), GRACE_CLOUD):
        out.append(Issue("dropbox_red", PROBLEM, tr("{0} no responde", nube),
                         tr("{0} no responde", nube),
                         tr("Hace {0} que no se consigue subir nada. La cola espera "
                            "intacta.",
                            _hace(now - d['down_since']))))
    cola = d.get("queue_growth") or {}
    if (d.get("pending") or 0) > QUEUE_ALARM and cola.get("growing"):
        out.append(Issue("dropbox_cola", PROBLEM,
                         tr("la cola de {0} crece ({1})", nube, d['pending']),
                         tr("La cola de {0} crece", nube),
                         tr("Hay {0} ficheros esperando y hace una hora había {1}: entran "
                            "más de los que salen.",
                            d['pending'], cola.get('before', 0))))

    # -- el propio archivado
    if c.get("last_dropped_at") and now - c["last_dropped_at"] < HORA:
        out.append(Issue("cola_llena", PROBLEM, tr("la cola de archivado se desborda"),
                         tr("La cola de archivado se desborda"),
                         tr("{0} evento(s) no cupieron en la cola y se dejaron para "
                            "después. El archivado no da abasto: aprieta los filtros o "
                            "sube los trabajadores.",
                            c.get('dropped', 0))))

    # El aviso que más importa: parecer sano sin estar archivando. Si el broker o
    # el share ya están señalados, esto sería repetir la misma avería.
    ultimo = st.get("last_archived_at") or 0
    ya_dicho = {i.key for i in out} & {"mqtt", "frigate", "share", "nas"}
    if (ultimo and not ya_dicho and m.get("connected")
            and (st.get("uptime") or 0) >= MIN_UPTIME_QUIET
            and now - ultimo > QUIET_HOURS * HORA):
        out.append(Issue("sin_archivar", PROBLEM,
                         tr("no se archiva nada desde hace {0}", _hace(now - ultimo)),
                         tr("No se archiva nada desde hace horas"),
                         tr("El último evento archivado es de hace {0}. Nada ha dado "
                            "error, así que conviene mirar si Frigate está detectando.",
                            _hace(now - ultimo))))
    return out


def _videos_perdidos(st: dict, th: Thresholds) -> list[Issue]:
    f = st.get("failures") or {}
    n = f.get("unreviewed") or 0
    if not n:
        return []

    motivos = []
    if n >= th.many:
        motivos.append(tr("{0} sin sincronizar (límite {1})", _videos(n), th.many))
    seguidos = f.get("burst") or 0
    if seguidos >= th.burst:
        motivos.append(tr("{0} fallidos en {1:.0f} min",
                          _videos(seguidos), th.burst_minutes))
    dia, eventos = f.get("last_day") or 0, f.get("events_last_day") or 0
    if eventos and dia >= th.percent_min and 100.0 * dia / eventos >= th.percent:
        motivos.append(tr("falla el {0:.1f} % de lo de hoy", 100.0 * dia / eventos))

    resto = tr("Están en la lista de fallidos, con su motivo: se pueden reintentar o "
               "marcar como revisados.")
    if motivos:
        return [Issue("videos_fallidos", PROBLEM, "; ".join(motivos),
                      tr("{0} sin sincronizar", _videos(n)),
                      f"{motivos[0][0].upper()}{motivos[0][1:]}. {resto}")]

    corto = tr("{0} sin sincronizar", _videos(n))
    u = f.get("latest") or {}
    if n == 1 and u:
        cuando = time.strftime(tr("%d/%m %H:%M"), time.localtime(u.get("event_time") or 0))
        destino = TITLES.get(u.get("dest"), "NAS")
        corto += f" ({destino}): {u.get('camera')}, {cuando}"
    return [Issue("videos_fallidos", WARNING, corto, tr("{0} sin sincronizar", _videos(n)),
                  tr("Agotaron los reintentos; el resto funciona. {0}", resto))]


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
