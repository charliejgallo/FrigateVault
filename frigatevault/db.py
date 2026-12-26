"""Estado propio en SQLite: qué se ha archivado y en qué situación está.

Esta base de datos es la que autoriza los borrados. El purgador solo puede tocar
ficheros que estén aquí registrados, con su ruta exacta: lo que no está en la
tabla es invisible para él, y por tanto intocable.

Las filas sobreviven al borrado como tombstones, para que el descubrimiento no
vuelva a copiar mañana lo que se purgó ayer.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS events (
    event_id     TEXT PRIMARY KEY,
    camera       TEXT NOT NULL,
    label        TEXT,
    start_time   REAL NOT NULL,
    end_time     REAL,
    selected     INTEGER NOT NULL DEFAULT 0,   -- pasó el filtro de vídeo
    reason       TEXT,                          -- por qué sí o por qué no
    source       TEXT,                          -- mqtt | db | backfill
    discovered_at REAL NOT NULL,
    processed_at REAL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    starred      INTEGER NOT NULL DEFAULT 0,  -- marcado: la purga no lo toca
    starred_at   REAL,
    note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_time);
CREATE INDEX IF NOT EXISTS idx_events_camera ON events(camera, start_time);
CREATE INDEX IF NOT EXISTS idx_events_label ON events(label, start_time);
-- El índice de `starred` no puede ir aquí: en una base de datos que viene de
-- una versión anterior, este script corre ANTES de que la migración añada la
-- columna, y crear un índice sobre algo que no existe aborta el arranque. Se
-- crea en `_migrate()`, después de asegurar las columnas.

CREATE TABLE IF NOT EXISTS files (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    kind         TEXT NOT NULL,                 -- video | snapshot | clean
    rel_path     TEXT NOT NULL UNIQUE,          -- relativa a la raíz del archivo
    size         INTEGER,
    sha256       TEXT,
    event_time   REAL NOT NULL,                 -- epoch del suceso: manda en la retención
    gaps         INTEGER NOT NULL DEFAULT 0,    -- tramos sin grabación en el vídeo
    gap_seconds  REAL NOT NULL DEFAULT 0,       -- cuánto falta en total
    nas_state    TEXT NOT NULL DEFAULT 'pending',
    nas_at       REAL,
    -- `dbx_*` es la copia en la nube, sea la que sea: se llaman así porque la
    -- primera fue Dropbox, y renombrarlas impediría volver a una versión anterior.
    dbx_state    TEXT NOT NULL DEFAULT 'pending',
    dbx_at       REAL,
    dbx_path     TEXT,
    cloud        TEXT NOT NULL DEFAULT 'dropbox', -- en qué servicio está esa copia
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);
-- Sin este índice, cada unión events→files recorría TODOS los ficheros por
-- cada evento: con 6.800 eventos y 13.000 ficheros la lista del visor tardaba
-- 90 s, y como la base se usa bajo un único cerrojo, mientras tanto se
-- paraba todo lo demás —el estado de Dropbox, las métricas, el healthcheck—.
CREATE INDEX IF NOT EXISTS idx_files_event ON files(event_id, nas_state);
CREATE INDEX IF NOT EXISTS idx_files_event_time ON files(event_time);
CREATE INDEX IF NOT EXISTS idx_files_nas ON files(nas_state, event_time);
CREATE INDEX IF NOT EXISTS idx_files_dbx ON files(dbx_state, event_time);

-- Estado que debe sobrevivir a un reinicio pero no es configuración: cosas que
-- el propio servicio aprende sobre su entorno y sería tonto volver a descubrir
-- desde cero cada vez que arranca.
CREATE TABLE IF NOT EXISTS state (
    key      TEXT PRIMARY KEY,
    value    TEXT NOT NULL,
    updated  REAL NOT NULL
);

-- Lo que no se pudo sincronizar tras agotar los reintentos. Tiene tabla propia
-- por tres motivos: sobrevive a los reinicios —una advertencia no puede
-- olvidarse porque el contenedor se actualice—, conserva el error original
-- aunque se reintente, y permite darlo por revisado SIN darlo por sincronizado.
CREATE TABLE IF NOT EXISTS failures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    dest         TEXT NOT NULL,                 -- nas | el servicio de nube
    event_id     TEXT NOT NULL,
    name         TEXT NOT NULL DEFAULT '',      -- rel_path; vacío si no llegó al NAS
    camera       TEXT,
    label        TEXT,
    event_time   REAL NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,    -- total, sumando los reintentos a mano
    error        TEXT,
    first_at     REAL NOT NULL,                 -- cuándo se dio por fallido
    failed_at    REAL NOT NULL,                 -- última vez que falló
    retry_at     REAL,                          -- devuelto a la cola, a la espera
    reviewed_at  REAL,
    resolved_at  REAL,                          -- ya no cuenta…
    outcome      TEXT,                          -- …por esto: synced | expired | dismissed
    UNIQUE (dest, event_id, name)
);
CREATE INDEX IF NOT EXISTS idx_failures_open ON failures(first_at)
    WHERE resolved_at IS NULL;

CREATE TABLE IF NOT EXISTS metrics (
    ts       REAL NOT NULL,
    name     TEXT NOT NULL,
    value    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metrics ON metrics(name, ts);
"""

# Estados posibles de un fichero en cada destino.
PENDING, WORKING, STORED, PURGED, FAILED, SKIPPED = (
    "pending", "working", "stored", "purged", "failed", "skipped")

# Destinos de la tabla de fallidos: el NAS, o el servicio de nube que tocara.
NAS, DROPBOX = "nas", "dropbox"

MAX_ATTEMPTS = 5


@dataclass
class FileRow:
    id: int
    event_id: str
    kind: str
    rel_path: str
    size: int | None
    event_time: float
    nas_state: str
    dbx_state: str


class Store:
    # Espera antes de cada reintento, que se dobla en cada uno. Sin ella los
    # cinco intentos se gastaban en cinco minutos, y cualquier avería que durase
    # seis daba el vídeo por perdido.
    BACKOFF_EVENT = 180.0      # 3, 6, 12 y 24 min
    BACKOFF_FILE = 60.0        # 1, 2, 4 y 8 min

    def __init__(self, path: str):
        self.path = path
        # `check_same_thread=False` más un lock: el trabajo se procesa en un hilo
        # y el panel (fase 3) leerá desde otro. Sin el lock, dos hilos entrando a
        # la vez corrompen el cursor; sin el flag, sqlite3 lo prohíbe de entrada.
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Añade columnas que no estaban en versiones anteriores.

        Una base de datos ya en marcha no se recrea: se le añade lo que falte.
        """
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(events)")}
        for nombre, tipo in (("attempts", "INTEGER NOT NULL DEFAULT 0"),
                             ("last_error", "TEXT"),
                             ("starred", "INTEGER NOT NULL DEFAULT 0"),
                             ("starred_at", "REAL"),
                             ("note", "TEXT"),
                             ("next_try_at", "REAL"),
                             ("has_clip", "INTEGER")):
            if nombre not in cols:
                self.conn.execute(f"ALTER TABLE events ADD COLUMN {nombre} {tipo}")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(files)")}
        for nombre, tipo in (("gap_seconds", "REAL NOT NULL DEFAULT 0"),
                             ("next_try_at", "REAL"),
                             ("cloud", "TEXT NOT NULL DEFAULT 'dropbox'")):
            if nombre not in cols:
                self.conn.execute(f"ALTER TABLE files ADD COLUMN {nombre} {tipo}")

        # Ahora sí: los índices que dependen de columnas recién añadidas.
        # Parcial a propósito — lo marcado es una minoría, y así el índice ocupa
        # lo de esa minoría y no una entrada por cada uno de los cientos de miles.
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_starred"
                          " ON events(start_time) WHERE starred = 1")
        # Igual con lo que falta por procesar: son un puñado entre cientos de
        # miles, y se pregunta por ellos cada pocos segundos.
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_events_unprocessed"
                          " ON events(start_time) WHERE processed_at IS NULL")
        self._migrate_failures()

    def _migrate_failures(self) -> None:
        """Lleva a la tabla de fallidos lo que ya estaba dado por perdido.

        `first_at` es la fecha del suceso y no la de hoy: son fallos viejos, y con
        la de hoy la actualización parecería una racha de fallos recientes.
        """
        self.conn.execute(
            "INSERT OR IGNORE INTO failures"
            " (dest,event_id,name,camera,label,event_time,attempts,error,first_at,failed_at)"
            " SELECT ?, event_id, '', camera, label, start_time, attempts, last_error,"
            "        discovered_at, discovered_at"
            "   FROM events WHERE processed_at IS NULL AND attempts >= ?",
            (NAS, MAX_ATTEMPTS))
        self.conn.execute(
            "INSERT OR IGNORE INTO failures"
            " (dest,event_id,name,camera,label,event_time,attempts,error,first_at,failed_at)"
            " SELECT ?, f.event_id, f.rel_path, e.camera, e.label, f.event_time, f.attempts,"
            "        f.last_error, COALESCE(f.nas_at, f.event_time),"
            "        COALESCE(f.nas_at, f.event_time)"
            "   FROM files f LEFT JOIN events e ON e.event_id = f.event_id"
            "  WHERE f.nas_state = ? AND f.dbx_state = ? AND f.attempts >= ?"
            # Si ya está apuntado a otro servicio, no se apunta también a este.
            "    AND NOT EXISTS (SELECT 1 FROM failures x WHERE x.dest <> ?"
            "                     AND x.event_id = f.event_id AND x.name = f.rel_path)",
            (DROPBOX, STORED, PENDING, MAX_ATTEMPTS, NAS))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # -- eventos -----------------------------------------------------------

    def seen(self, event_id: str) -> bool:
        """¿Conocemos ya este evento?

        Cierto también para los ya purgados: su tombstone impide que el
        descubrimiento los vuelva a traer.
        """
        with self._lock:
            return self.conn.execute(
                "SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone() is not None

    def add_event(self, event_id: str, camera: str, label: str, start: float,
                  end: float | None, *, selected: bool, reason: str, source: str,
                  has_clip: bool | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO events"
                " (event_id,camera,label,start_time,end_time,selected,reason,source,"
                "  discovered_at,has_clip)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, camera, label, start, end, int(selected), reason, source,
                 time.time(), None if has_clip is None else int(has_clip)))

    def mark_processed(self, event_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE events SET processed_at=?, last_error=NULL WHERE event_id=?",
                (time.time(), event_id))
            self.resolve_failure(NAS, event_id)

    def mark_event_failed(self, event_id: str, error: str, *,
                          final: bool = False) -> bool:
        """Deja el evento sin procesar para que se reintente.

        Si un fallo transitorio marcase el evento como hecho, su vídeo se
        perdería para siempre aunque el problema durase dos minutos. Queda
        pendiente, con la cuenta de intentos subida y una espera que crece.

        Al agotar los intentos —o con `final`, cuando se sabe que repetir no
        sirve— pasa a la lista de fallidos. Devuelve si eso ha ocurrido.
        """
        now = time.time()
        with self._lock:
            r = self.conn.execute(
                "SELECT camera,label,start_time,attempts FROM events WHERE event_id=?",
                (event_id,)).fetchone()
            if r is None:
                return False
            hechos = r["attempts"] + 1
            agotado = final or hechos >= MAX_ATTEMPTS
            self.conn.execute(
                "UPDATE events SET attempts=?, last_error=?, next_try_at=? WHERE event_id=?",
                (max(hechos, MAX_ATTEMPTS) if agotado else hechos, error[:500],
                 now + self.BACKOFF_EVENT * 2 ** (hechos - 1), event_id))
            if agotado:
                self._record_failure(NAS, event_id, "", r["camera"], r["label"],
                                     r["start_time"], hechos, error, now)
        return agotado

    def defer_event(self, event_id: str, error: str, *, delay: float = 180.0) -> None:
        """Lo deja para más tarde **sin** gastar un intento.

        Es para cuando no falla el vídeo sino lo de alrededor: el servidor de
        Frigate apagado, el NAS sin responder. Contarlo como intento costó un
        vídeo real: el servidor estuvo ocho horas caído y el evento se dio por
        perdido a los seis minutos.
        """
        with self._lock:
            self.conn.execute(
                "UPDATE events SET last_error=?, next_try_at=? WHERE event_id=?",
                (error[:500], time.time() + delay, event_id))

    def event_error(self, event_id: str) -> str:
        with self._lock:
            r = self.conn.execute("SELECT last_error FROM events WHERE event_id=?",
                                  (event_id,)).fetchone()
        return (r["last_error"] or "") if r else ""

    def retryable_events(self, *, max_attempts: int = MAX_ATTEMPTS, limit: int = 50,
                         older_than: float = 0.0) -> list[sqlite3.Row]:
        """Eventos pendientes que aún pueden intentarse.

        Incluye los que **nunca llegaron a intentarse**, no solo los que
        fallaron. La cola vive en memoria: cada reinicio del servicio —y un NAS
        se reinicia— se la lleva por delante, dejando en la base de datos
        eventos registrados que nadie va a recoger. Si esta consulta exigiera
        `attempts > 0`, esos se perderían para siempre aunque su grabación
        siguiera intacta en Frigate.
        """
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM events WHERE processed_at IS NULL"
                "   AND attempts < ?"
                # Lo recuperado de Frigate no está en ninguna cola: no hay que
                # dejarle tiempo. Y va detrás de lo demás, que es más urgente.
                "   AND (discovered_at < ? OR source = 'backfill')"
                "   AND COALESCE(next_try_at, 0) <= ?"
                " ORDER BY COALESCE(source, '') = 'backfill', start_time LIMIT ?",
                (max_attempts, time.time() - older_than, time.time(), limit)).fetchall()

    def known_events(self, since: float, until: float) -> set[str]:
        with self._lock:
            return {r["event_id"] for r in self.conn.execute(
                "SELECT event_id FROM events WHERE start_time BETWEEN ? AND ?",
                (since, until))}

    def backfill_pending(self) -> int:
        with self._lock:
            return self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE processed_at IS NULL"
                " AND attempts < ? AND source = 'backfill'", (MAX_ATTEMPTS,)).fetchone()[0]

    def last_archived_at(self) -> float:
        """Cuándo ocurrió el último evento archivado.

        Sale de la base y no de un contador en memoria: tras un reinicio el
        contador vale cero y un servicio que no recibe nada parecería recién
        estrenado en vez de averiado.
        """
        with self._lock:
            r = self.conn.execute(
                "SELECT processed_at FROM events ORDER BY start_time DESC LIMIT 20").fetchall()
        return max((x["processed_at"] or 0.0 for x in r), default=0.0)

    def events_since(self, since: float) -> int:
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM events WHERE start_time >= ?",
                                     (since,)).fetchone()[0]

    def failed_event_counts(self) -> tuple[int, int]:
        """`(reintentables, abandonados)`."""
        with self._lock:
            r = self.conn.execute(
                "SELECT SUM(attempts < ?) reint, SUM(attempts >= ?) aband"
                "  FROM events WHERE processed_at IS NULL",
                (MAX_ATTEMPTS, MAX_ATTEMPTS)).fetchone()
        return int(r["reint"] or 0), int(r["aband"] or 0)

    def pending_events(self, limit: int = 100) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM events WHERE processed_at IS NULL ORDER BY start_time LIMIT ?",
                (limit,)).fetchall()

    # -- fallidos ----------------------------------------------------------

    def _record_failure(self, dest: str, event_id: str, name: str, camera: str,
                        label: str, event_time: float, attempts: int, error: str,
                        now: float) -> None:
        self.conn.execute(
            "INSERT INTO failures (dest,event_id,name,camera,label,event_time,attempts,"
            "                      error,first_at,failed_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(dest,event_id,name) DO UPDATE SET"
            "   attempts = failures.attempts + excluded.attempts,"
            "   error = excluded.error, failed_at = excluded.failed_at,"
            # Que vuelva a fallar al reintentarlo a mano no es un fallo nuevo: si
            # moviera `first_at`, tres reintentos parecerían una racha.
            "   first_at = CASE WHEN failures.resolved_at IS NULL"
            "                   THEN failures.first_at ELSE excluded.first_at END,"
            "   retry_at = NULL, reviewed_at = NULL, resolved_at = NULL, outcome = NULL",
            (dest, event_id, name, camera, label, event_time, attempts,
             (error or "")[:500], now, now))

    def resolve_failure(self, dest: str, event_id: str, name: str = "") -> bool:
        """Terminó sincronizando: deja de contar por sí solo.

        Si llegó a una nube, da igual en cuál había fallado: la copia ya existe.
        """
        with self._lock:
            cur = self.conn.execute(
                "UPDATE failures SET resolved_at=?, outcome='synced', retry_at=NULL"
                " WHERE (dest = ?) = ? AND event_id=? AND name=? AND resolved_at IS NULL",
                (time.time(), NAS, dest == NAS, event_id, name))
        return cur.rowcount > 0

    def list_failures(self, *, limit: int = 200) -> list[dict]:
        """Los pendientes, con lo no revisado primero."""
        with self._lock:
            filas = self.conn.execute(
                "SELECT x.*, f.id file_id, f.size, f.kind"
                "  FROM failures x"
                "  LEFT JOIN files f ON x.name <> '' AND f.rel_path = x.name"
                "                   AND f.nas_state = 'stored'"
                " WHERE x.resolved_at IS NULL"
                " ORDER BY x.reviewed_at IS NOT NULL, x.failed_at DESC, x.id DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in filas]

    def failure_stats(self, *, burst_window: float = 3600.0,
                      now: float | None = None) -> dict:
        """Cuántos **vídeos** hay sin sincronizar.

        Se cuentan eventos y no ficheros: el vídeo y la imagen de un mismo suceso
        que fallan juntos son una pérdida, no dos.
        """
        now = time.time() if now is None else now
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(DISTINCT event_id) total,"
                "  COUNT(DISTINCT CASE WHEN reviewed_at IS NULL THEN event_id END) unrev,"
                "  COUNT(DISTINCT CASE WHEN reviewed_at IS NULL AND first_at >= ?"
                "                      THEN event_id END) burst,"
                "  COUNT(DISTINCT CASE WHEN reviewed_at IS NULL AND first_at >= ?"
                "                      THEN event_id END) dia"
                "  FROM failures WHERE resolved_at IS NULL",
                (now - burst_window, now - 86400)).fetchone()
            u = self.conn.execute(
                "SELECT dest,event_id,name,camera,event_time,error FROM failures"
                " WHERE resolved_at IS NULL AND reviewed_at IS NULL"
                " ORDER BY failed_at DESC, id DESC LIMIT 1").fetchone()
        return {"total": r["total"], "unreviewed": r["unrev"],
                "reviewed": r["total"] - r["unrev"], "burst": r["burst"],
                "last_day": r["dia"], "events_last_day": self.events_since(now - 86400),
                "latest": dict(u) if u else None}

    def _open_failures(self, ids: list[int] | None, extra: str = "") -> list[sqlite3.Row]:
        sql = "SELECT * FROM failures WHERE resolved_at IS NULL" + extra
        if ids is None:
            return self.conn.execute(sql).fetchall()
        if not ids:
            return []
        return self.conn.execute(
            f"{sql} AND id IN ({','.join('?' * len(ids))})", [int(i) for i in ids]).fetchall()

    def retry_failures(self, ids: list[int] | None = None, *, dest: str = "") -> int:
        """Devuelve a la cola estos fallidos, o todos los no revisados. Con `dest`,
        solo los del NAS (`NAS`) o los de la nube (cualquier otro).

        Siguen en la lista hasta que sincronicen: pulsar «reintentar» no es
        haberlo conseguido. Y no se borra el último error, que es la única pista
        de qué pasó si vuelve a fallar.
        """
        now = time.time()
        with self._lock:
            extra = "" if ids is not None else " AND reviewed_at IS NULL"
            filas = [r for r in self._open_failures(ids, extra)
                     if not dest or (r["dest"] == NAS) == (dest == NAS)]
            for r in filas:
                if r["dest"] == NAS:
                    self.conn.execute(
                        "UPDATE events SET attempts=0, next_try_at=NULL"
                        " WHERE event_id=? AND processed_at IS NULL", (r["event_id"],))
                else:
                    self.conn.execute(
                        "UPDATE files SET attempts=0, next_try_at=NULL, dbx_state=?"
                        " WHERE rel_path=? AND dbx_state IN (?,?)",
                        (PENDING, r["name"], PENDING, SKIPPED))
                self.conn.execute(
                    "UPDATE failures SET retry_at=?, reviewed_at=NULL WHERE id=?",
                    (now, r["id"]))
        return len(filas)

    def review_failures(self, ids: list[int] | None = None, *, reviewed: bool = True) -> int:
        """Los marca como vistos. No los da por sincronizados: siguen contando."""
        with self._lock:
            filas = self._open_failures(ids)
            filas = [r for r in filas if bool(r["reviewed_at"]) != reviewed]
            for r in filas:
                self.conn.execute("UPDATE failures SET reviewed_at=? WHERE id=?",
                                  (time.time() if reviewed else None, r["id"]))
        return len(filas)

    def dismiss_failures(self, ids: list[int] | None = None) -> int:
        """Quita de la lista los **revisados**. Sin revisar no se puede.

        No los da por sincronizados: el registro queda, con su error, y el suceso
        sigue sin procesar. Solo dejan de mostrarse y de contar.
        """
        with self._lock:
            filas = self._open_failures(ids, " AND reviewed_at IS NOT NULL")
            for r in filas:
                self.conn.execute(
                    "UPDATE failures SET resolved_at=?, outcome='dismissed' WHERE id=?",
                    (time.time(), r["id"]))
        return len(filas)

    def expire_failures(self, cutoff: float) -> int:
        """Cierra los **revisados** que ya habrían vencido por retención.

        Lo no revisado no vence nunca: es justo lo que falta por mirar.
        """
        with self._lock:
            cur = self.conn.execute(
                "UPDATE failures SET resolved_at=?, outcome='expired'"
                " WHERE resolved_at IS NULL AND reviewed_at IS NOT NULL AND event_time < ?",
                (time.time(), cutoff))
        return cur.rowcount

    def _protected_names(self) -> set[str]:
        """Ficheros que la purga no debe tocar: no están en la nube y nadie lo sabe
        todavía, así que la del NAS es la única copia que queda."""
        return {r["name"] for r in self.conn.execute(
            "SELECT name FROM failures WHERE dest <> ? AND resolved_at IS NULL"
            " AND reviewed_at IS NULL", (NAS,))}

    # -- ficheros ----------------------------------------------------------

    def add_file(self, event_id: str, kind: str, rel_path: str, event_time: float,
                 *, size: int | None = None, sha256: str | None = None,
                 gaps: int = 0, gap_seconds: float = 0.0,
                 nas_state: str = STORED) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO files"
                " (event_id,kind,rel_path,size,sha256,event_time,gaps,gap_seconds,"
                "  nas_state,nas_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, kind, rel_path, size, sha256, event_time, gaps,
                 gap_seconds, nas_state, time.time()))

    def latest_files(self, limit: int) -> list[str]:
        with self._lock:
            return [r["rel_path"] for r in self.conn.execute(
                "SELECT rel_path FROM files WHERE nas_state=?"
                " ORDER BY event_time DESC LIMIT ?", (STORED, limit))]

    def files_older_than(self, cutoff: float, *, state: str = STORED) -> list[FileRow]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT f.id,f.event_id,f.kind,f.rel_path,f.size,f.event_time,"
                "       f.nas_state,f.dbx_state"
                "  FROM files f"
                "  LEFT JOIN events e ON e.event_id = f.event_id"
                " WHERE f.nas_state=? AND f.event_time < ?"
                # Lo marcado se queda: es exactamente para lo que sirve marcarlo.
                "   AND COALESCE(e.starred, 0) = 0"
                " ORDER BY f.event_time", (state, cutoff)).fetchall()
            intocables = self._protected_names()
        return [FileRow(**dict(r)) for r in rows if r["rel_path"] not in intocables]

    def files_by_age(self, *, state: str = STORED,
                     include_protected: bool = False) -> list[FileRow]:
        """Todo lo almacenado, de más antiguo a más reciente (purga por cuota).

        Lo marcado y lo que falló hacia Dropbox sin revisar no sale, porque esto
        es la lista de candidatos a borrar. Quien solo quiera comparar con el
        disco lo pide todo con `include_protected`.
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT f.id,f.event_id,f.kind,f.rel_path,f.size,f.event_time,"
                "       f.nas_state,f.dbx_state"
                "  FROM files f"
                "  LEFT JOIN events e ON e.event_id = f.event_id"
                " WHERE f.nas_state=? AND (? OR COALESCE(e.starred, 0) = 0)"
                " ORDER BY f.event_time", (state, int(include_protected))).fetchall()
            intocables = set() if include_protected else self._protected_names()
        return [FileRow(**dict(r)) for r in rows if r["rel_path"] not in intocables]

    def mark_purged(self, file_id: int) -> None:
        with self._lock:
            self.conn.execute("UPDATE files SET nas_state=?, nas_at=? WHERE id=?",
                              (PURGED, time.time(), file_id))

    # -- la nube -----------------------------------------------------------

    def files_pending_upload(self, limit: int = 50, *,
                             max_attempts: int = MAX_ATTEMPTS) -> list[FileRow]:
        """Lo que falta por subir, de más reciente a más antiguo.

        Es una copia de seguridad fuera de casa: si hay atasco, lo que más urge
        resguardar es lo que acaba de pasar —lo que alguien querría ver mañana si
        se llevan el NAS—, no lo de hace una semana, que ya lleva días a salvo en
        el NAS y está a punto de vencer en la nube igualmente. Lo viejo espera; si
        vence antes de que le toque, `_upload_one` lo salta en vez de subirlo para
        borrarlo.

        Se dejan fuera los que ya fallaron demasiadas veces: reintentar en bucle
        un fichero imposible bloquearía la cola detrás de él.
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,event_id,kind,rel_path,size,event_time,nas_state,dbx_state"
                " FROM files WHERE nas_state=? AND dbx_state=? AND attempts < ?"
                "   AND COALESCE(next_try_at, 0) <= ?"
                " ORDER BY event_time DESC, id DESC LIMIT ?",
                (STORED, PENDING, max_attempts, time.time(), limit)).fetchall()
        return [FileRow(**dict(r)) for r in rows]

    def count_pending_upload(self) -> tuple[int, int]:
        """`(pendientes, atascados)`. Los atascados agotaron sus reintentos."""
        with self._lock:
            r = self.conn.execute(
                "SELECT SUM(attempts < ?) pend, SUM(attempts >= ?) atas FROM files"
                " WHERE nas_state=? AND dbx_state=?",
                (MAX_ATTEMPTS, MAX_ATTEMPTS, STORED, PENDING)).fetchone()
        return int(r["pend"] or 0), int(r["atas"] or 0)

    def mark_uploaded(self, file_id: int, path: str, cloud: str = DROPBOX) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE files SET dbx_state=?, dbx_at=?, dbx_path=?, cloud=?,"
                " last_error=NULL WHERE id=?",
                (STORED, time.time(), path, cloud, file_id))
            r = self.conn.execute("SELECT event_id, rel_path FROM files WHERE id=?",
                                  (file_id,)).fetchone()
            if r:
                self.resolve_failure(cloud, r["event_id"], r["rel_path"])

    def mark_upload_failed(self, file_id: int, error: str, cloud: str = DROPBOX) -> bool:
        """Cuenta un intento. Al agotarlos sale de la cola y entra en la lista de
        fallidos; el fichero del NAS se queda donde está. Devuelve si se agotó."""
        now = time.time()
        with self._lock:
            r = self.conn.execute(
                "SELECT f.event_id, f.rel_path, f.event_time, f.attempts, e.camera, e.label"
                "  FROM files f LEFT JOIN events e ON e.event_id = f.event_id"
                " WHERE f.id=?", (file_id,)).fetchone()
            if r is None:
                return False
            hechos = r["attempts"] + 1
            self.conn.execute(
                "UPDATE files SET attempts=?, last_error=?, next_try_at=? WHERE id=?",
                (hechos, error[:500], now + self.BACKOFF_FILE * 2 ** (hechos - 1), file_id))
            if hechos < MAX_ATTEMPTS:
                return False
            self._record_failure(cloud, r["event_id"], r["rel_path"], r["camera"],
                                 r["label"], r["event_time"], hechos, error, now)
        return True

    def mark_upload_skipped(self, file_id: int, reason: str) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE files SET dbx_state=?, dbx_at=?, last_error=? WHERE id=?",
                (SKIPPED, time.time(), reason[:500], file_id))
            # Si venía de un reintento a mano, sigue sin estar en la nube: se dice
            # por qué, en vez de dejarlo «reintentando» para siempre.
            self.conn.execute(
                "UPDATE failures SET error=?, retry_at=NULL, failed_at=?"
                " WHERE dest <> ? AND resolved_at IS NULL"
                "   AND name=(SELECT rel_path FROM files WHERE id=?)",
                (f"no se subió: {reason}"[:500], time.time(), NAS, file_id))

    def files_in_cloud_older_than(self, cutoff: float, cloud: str = DROPBOX, *,
                                  limit: int = 0) -> list[FileRow]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT id,event_id,kind,rel_path,size,event_time,nas_state,dbx_state"
                " FROM files WHERE dbx_state=? AND event_time < ? AND cloud=?"
                " ORDER BY event_time LIMIT ?",
                (STORED, cutoff, cloud, limit or -1)).fetchall()
        return [FileRow(**dict(r)) for r in rows]

    def cloud_path(self, file_id: int) -> str | None:
        with self._lock:
            r = self.conn.execute("SELECT dbx_path FROM files WHERE id=?",
                                  (file_id,)).fetchone()
        return r["dbx_path"] if r else None

    def mark_cloud_purged(self, file_ids: list[int]) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany("UPDATE files SET dbx_state=?, dbx_at=? WHERE id=?",
                                      [(PURGED, now, i) for i in file_ids])
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    # -- marcado -----------------------------------------------------------

    def set_starred(self, event_id: str, starred: bool, note: str = "") -> bool:
        """Marca o desmarca un evento. Lo marcado sobrevive a la purga."""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE events SET starred=?, starred_at=?, note=? WHERE event_id=?",
                (int(starred), time.time() if starred else None,
                 note or None, event_id))
        return cur.rowcount > 0

    def starred_stats(self) -> dict:
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(DISTINCT e.event_id) eventos,"
                "       COALESCE(SUM(f.size),0) bytes"
                "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
                "                                 AND f.nas_state='stored'"
                " WHERE e.starred = 1").fetchone()
        return {"events": r["eventos"], "bytes": r["bytes"]}

    def is_starred(self, event_id: str) -> bool:
        with self._lock:
            r = self.conn.execute("SELECT starred FROM events WHERE event_id=?",
                                  (event_id,)).fetchone()
        return bool(r and r["starred"])

    def cloud_totals(self, cloud: str = DROPBOX) -> dict:
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes, MIN(event_time) oldest"
                "  FROM files WHERE dbx_state=? AND cloud=?", (STORED, cloud)).fetchone()
        return {"files": r["n"], "bytes": r["bytes"], "oldest": r["oldest"]}

    def has_purged(self) -> bool:
        """¿Ha purgado alguna vez? Entonces borrar lo viejo ya es la rutina."""
        with self._lock:
            return self.conn.execute("SELECT 1 FROM files WHERE nas_state=? LIMIT 1",
                                     (PURGED,)).fetchone() is not None

    def totals(self) -> dict:
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes, MIN(event_time) oldest,"
                " MAX(event_time) newest FROM files WHERE nas_state=?", (STORED,)).fetchone()
        return {"files": r["n"], "bytes": r["bytes"],
                "oldest": r["oldest"], "newest": r["newest"]}

    # -- estado aprendido --------------------------------------------------

    def get_state(self, key: str, default: str = "") -> str:
        with self._lock:
            r = self.conn.execute("SELECT value FROM state WHERE key=?",
                                  (key,)).fetchone()
        return r["value"] if r else default

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO state (key,value,updated) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                "                                updated=excluded.updated",
                (key, str(value), time.time()))

    def record(self, name: str, value: float) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO metrics (ts,name,value) VALUES (?,?,?)",
                              (time.time(), name, value))
