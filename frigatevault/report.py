"""Informe periódico: qué se archivó, a qué ritmo y cuánto margen queda.

Pensado para leerse de una vez, no para explorarlo: si hace falta navegar por
él, ya existe el panel. Por eso son pocas cifras y una frase que dice si hay que
hacer algo.
"""

from __future__ import annotations

import time

GIB = 1024 ** 3
DIA = 86400.0


def _human(n: float) -> str:
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PiB"


def build(store, forecast: dict, *, days: float = 7.0, now: float | None = None) -> dict:
    # `or` no vale: un `now` de 0 es falso y se acabaría usando la hora actual
    # en su lugar, que es justo lo que el parámetro existe para evitar.
    now = time.time() if now is None else now
    desde = now - days * DIA

    with store._lock:
        tot = store.conn.execute(
            "SELECT COUNT(DISTINCT e.event_id) eventos,"
            "       COUNT(DISTINCT CASE WHEN e.selected THEN e.event_id END) con_video,"
            "       MIN(e.start_time) primero"
            "  FROM events e WHERE e.start_time >= ?", (desde,)).fetchone()
        arch = store.conn.execute(
            "SELECT COUNT(*) ficheros, COALESCE(SUM(size),0) bytes,"
            "       SUM(kind='video') videos, SUM(gaps > 0) con_huecos"
            "  FROM files WHERE event_time >= ?", (desde,)).fetchone()
        por_camara = store.conn.execute(
            "SELECT e.camera camera, COUNT(DISTINCT e.event_id) eventos,"
            "       COALESCE(SUM(f.size),0) bytes"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            " WHERE e.start_time >= ? GROUP BY e.camera ORDER BY bytes DESC", (desde,)).fetchall()
        por_dia = store.conn.execute(
            "SELECT date(e.start_time,'unixepoch','localtime') dia,"
            "       COUNT(DISTINCT e.event_id) eventos,"
            "       COALESCE(SUM(f.size),0) bytes"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            " WHERE e.start_time >= ? GROUP BY dia ORDER BY dia", (desde,)).fetchall()
        purgados = store.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM files"
            " WHERE nas_state='purged' AND nas_at >= ?", (desde,)).fetchone()
        dbx = store.conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM files"
            " WHERE dbx_state='stored' AND dbx_at >= ?", (desde,)).fetchone()

    # El periodo real puede ser menor que el pedido si el servicio lleva poco:
    # dividir por siete días lo que se observó en dos falsearía el ritmo.
    observado = max((now - max(tot["primero"] or desde, desde)) / DIA, 1e-6)
    bytes_dia = (arch["bytes"] or 0) / observado

    dias_restantes = forecast.get("days")
    manda = forecast.get("binding", "?")
    if not isinstance(dias_restantes, (int, float)):
        veredicto = ("A este ritmo el tope no se alcanza; la retención por tiempo "
                     "manda sola.")
    elif forecast.get("purging"):
        veredicto = (f"El archivo está en régimen: cada día se borra lo más antiguo, "
                     f"y manda el {manda}.")
    elif dias_restantes <= 7:
        veredicto = (f"Atención: la purga empieza en {dias_restantes:.0f} día(s) "
                     f"y manda el {manda}.")
    else:
        veredicto = (f"La purga empezará en {dias_restantes:.0f} días; manda el {manda}.")

    return {
        "days": days,
        "observed_days": observado,
        "from": desde, "to": now,
        "events": tot["eventos"] or 0,
        "with_video": tot["con_video"] or 0,
        "files": arch["ficheros"] or 0,
        "videos": arch["videos"] or 0,
        "with_gaps": arch["con_huecos"] or 0,
        "bytes": arch["bytes"] or 0,
        "bytes_per_day": bytes_dia,
        "purged": {"files": purgados["n"] or 0, "bytes": purgados["bytes"] or 0},
        "to_dropbox": {"files": dbx["n"] or 0, "bytes": dbx["bytes"] or 0},
        "by_camera": [dict(r) for r in por_camara],
        "by_day": [dict(r) for r in por_dia],
        "used_bytes": forecast.get("used_bytes", 0),
        "quota_bytes": forecast.get("quota_bytes", 0),
        "verdict": veredicto,
    }


def as_text(r: dict) -> str:
    """El mismo informe en texto plano, para una notificación."""
    lineas = [
        f"FrigateVault — últimos {r['days']:.0f} días",
        "",
        f"Eventos vistos     : {r['events']}  ({r['with_video']} con vídeo)",
        f"Archivado          : {r['files']} ficheros, {_human(r['bytes'])}",
        f"Ritmo              : {_human(r['bytes_per_day'])}/día",
        f"Copiado a Dropbox  : {r['to_dropbox']['files']} ficheros, "
        f"{_human(r['to_dropbox']['bytes'])}",
    ]
    if r["purged"]["files"]:
        lineas.append(f"Purgado            : {r['purged']['files']} ficheros, "
                      f"{_human(r['purged']['bytes'])}")
    if r["with_gaps"]:
        lineas.append(f"Con huecos         : {r['with_gaps']} vídeos a los que les "
                      f"faltaba grabación")
    if r["quota_bytes"]:
        pct = 100 * r["used_bytes"] / r["quota_bytes"]
        lineas.append(f"Ocupación          : {_human(r['used_bytes'])} de "
                      f"{_human(r['quota_bytes'])} ({pct:.1f} %)")
    lineas += ["", "Por cámara:"]
    for c in r["by_camera"]:
        lineas.append(f"  {c['camera']:14s} {c['eventos']:5d} eventos  "
                      f"{_human(c['bytes']):>10s}")
    lineas += ["", r["verdict"]]
    if r["observed_days"] < r["days"] * 0.8:
        lineas.append(f"(solo se han observado {r['observed_days']:.1f} días)")
    return "\n".join(lineas)
