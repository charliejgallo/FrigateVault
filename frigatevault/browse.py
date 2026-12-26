"""Consulta del archivo: filtros y paginación.

El detalle que decide si esto sirve o no es la **paginación por cursor**. Con
9.000 eventos diarios y 90 días de retención la tabla llega a 810.000 filas, y
`LIMIT … OFFSET` obliga a la base a recorrer y descartar todo lo anterior: la
página 500 tarda cientos de veces más que la primera. Con un cursor sobre
`(start_time, event_id)` se usa el índice y la página 5.000 cuesta lo mismo que
la primera.

El desempate por `event_id` no es un adorno: dos eventos pueden empezar en el
mismo instante —seis cámaras mirando lo mismo— y sin él uno se repetiría en dos
páginas o se saltaría entero.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field


@dataclass
class Filters:
    since: float | None = None
    until: float | None = None
    cameras: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    min_duration: float = 0.0
    max_duration: float = 0.0
    hours: list[int] = field(default_factory=list)   # franja horaria local
    with_video: bool | None = None
    with_gaps: bool | None = None
    starred: bool | None = None

    def where(self) -> tuple[str, list]:
        cond, args = ["1=1"], []
        if self.since is not None:
            cond.append("e.start_time >= ?"); args.append(self.since)
        if self.until is not None:
            cond.append("e.start_time <= ?"); args.append(self.until)
        if self.cameras:
            cond.append(f"e.camera IN ({','.join('?' * len(self.cameras))})")
            args += self.cameras
        if self.labels:
            cond.append(f"e.label IN ({','.join('?' * len(self.labels))})")
            args += self.labels
        if self.min_duration:
            cond.append("(e.end_time - e.start_time) >= ?"); args.append(self.min_duration)
        if self.max_duration:
            cond.append("(e.end_time - e.start_time) <= ?"); args.append(self.max_duration)
        if self.hours:
            # La franja se interpreta en hora local, que es como la piensa quien
            # busca "lo de anoche", y puede cruzar la medianoche sin problema.
            marcas = ','.join('?' * len(self.hours))
            cond.append(f"CAST(strftime('%H', e.start_time, 'unixepoch', 'localtime')"
                        f" AS INTEGER) IN ({marcas})")
            args += [int(h) for h in self.hours]
        if self.with_video is not None:
            cond.append("e.selected = ?"); args.append(int(self.with_video))
        if self.starred is not None:
            cond.append("e.starred = ?"); args.append(int(self.starred))
        if self.with_gaps is not None:
            sub = ("EXISTS" if self.with_gaps else "NOT EXISTS")
            cond.append(f"{sub} (SELECT 1 FROM files g WHERE g.event_id = e.event_id"
                        f" AND g.gaps > 0)")
        return " AND ".join(cond), args


def encode_cursor(start_time: float, event_id: str) -> str:
    return base64.urlsafe_b64encode(
        json.dumps([start_time, event_id]).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[float, str] | None:
    if not cursor:
        return None
    try:
        relleno = "=" * (-len(cursor) % 4)
        t, eid = json.loads(base64.urlsafe_b64decode(cursor + relleno))
        return float(t), str(eid)
    except Exception:      # noqa: BLE001 - un cursor manipulado no rompe nada
        return None


def _page_sql(where: str, args: list, orden: str, n: int) -> tuple[str, list]:
    """Primero se elige la página y después se le unen sus ficheros.

    Al revés —unir y agrupar todos los eventos para quedarse con 30— el coste
    crece con el archivo entero aunque solo se muestre una página.
    """
    sql = (
        "SELECT e.event_id, e.camera, e.label, e.start_time, e.end_time,"
        "       e.selected, e.reason, e.starred, e.note, e.processed_at,"
        "       MAX(CASE WHEN f.kind='video' THEN f.id END) video_id,"
        "       MAX(CASE WHEN f.kind='snapshot' THEN f.id END) snapshot_id,"
        "       COALESCE(SUM(f.size),0) bytes,"
        "       COALESCE(MAX(f.gaps),0) gaps,"
        "       COALESCE(MAX(f.gap_seconds),0) gap_seconds"
        "  FROM (SELECT e.* FROM events e"
        f"        WHERE {where}"
        f"        ORDER BY e.start_time {orden}, e.event_id {orden} LIMIT ?) e"
        "  LEFT JOIN files f ON f.event_id = e.event_id AND f.nas_state='stored'"
        "  GROUP BY e.event_id"
        f" ORDER BY e.start_time {orden}, e.event_id {orden}")
    return sql, [*args, n]


def query(store, f: Filters, *, limit: int = 60, cursor: str = "",
          order: str = "desc") -> dict:
    """Una página de eventos con sus ficheros."""
    limit = max(1, min(limit, 200))
    where, args = f.where()
    desc = order != "asc"

    pos = decode_cursor(cursor)
    if pos:
        # Comparación de tuplas: mismo instante, desempata el id.
        cmp = "<" if desc else ">"
        where += f" AND (e.start_time, e.event_id) {cmp} (?, ?)"
        args += [pos[0], pos[1]]

    orden = "DESC" if desc else "ASC"
    sql, args = _page_sql(where, args, orden, limit + 1)

    with store._lock:
        filas = store.conn.execute(sql, args).fetchall()

    # Se pide uno de más para saber si hay página siguiente sin contar el total,
    # que con 810.000 filas sería el doble de trabajo que traer la página.
    hay_mas = len(filas) > limit
    filas = filas[:limit]

    items = []
    for r in filas:
        d = dict(r)
        d["duration"] = ((r["end_time"] or r["start_time"]) - r["start_time"])
        d["starred"] = bool(r["starred"])
        d["selected"] = bool(r["selected"])
        items.append(d)

    siguiente = ""
    if hay_mas and items:
        siguiente = encode_cursor(items[-1]["start_time"], items[-1]["event_id"])
    return {"items": items, "next_cursor": siguiente, "has_more": hay_mas}


def counts(store, f: Filters) -> dict:
    """Cuántos hay y cuánto ocupan. Se pide aparte porque contar es caro."""
    where, args = f.where()
    with store._lock:
        r = store.conn.execute(
            "SELECT COUNT(*) n FROM (SELECT e.event_id FROM events e"
            f" WHERE {where} LIMIT 100000)", args).fetchone()
        b = store.conn.execute(
            "SELECT COALESCE(SUM(f.size),0) bytes FROM events e"
            "  JOIN files f ON f.event_id = e.event_id AND f.nas_state='stored'"
            f" WHERE {where}", args).fetchone()
    return {"events": r["n"], "bytes": b["bytes"], "capped": r["n"] >= 100000}
