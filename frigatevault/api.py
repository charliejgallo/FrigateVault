"""API del panel.

Todo lo que la interfaz necesita para configurar y vigilar el archivo sin tocar
ficheros ni reiniciar nada.

Dos cosas no se exponen nunca: las contraseñas (ni al leer la configuración ni en
los mensajes de error) y el borrado sin simulación previa. `POST /api/purge`
simula por defecto; hay que pedir explícitamente que ejecute.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import COOKIE, SessionStore, Throttle, verify_password

from . import config as cfgmod
from . import backup
from . import browse as browsemod
from . import i18n
from . import media as mediamod
from .cloud import TITLES
from .dropbox import DropboxAuthError, DropboxError, authorize_url, pkce_pair
from .filters import VideoFilter
from .frigate_db import FrigateDbError
from .i18n import tr
from .mqtt import MqttError
from .recovery import StalePlan
from .service import Service
from .smb import SmbClient, SmbError
from .version import VERSION

log = logging.getLogger(__name__)

WEB_DIR = os.path.join(os.path.dirname(__file__), "web")

_state: dict[str, Any] = {"service": None, "config_path": cfgmod.DEFAULT_PATH}

sessions = SessionStore()
throttle = Throttle()

# Lo único que responde sin sesión. `/healthz` no dice nada del archivo: solo si
# el servicio está vivo, que es lo que necesita el healthcheck del contenedor.
PUBLIC_PATHS = {"/healthz", "/api/login", "/api/auth", "/icon.svg", "/favicon.ico",
                "/i18n.js"}


def service() -> Service:
    s = _state.get("service")
    if s is None:
        raise HTTPException(503, tr("el servicio no está en marcha"))
    return s


# -- modelos de entrada ----------------------------------------------------

class FilterIn(BaseModel):
    enabled: bool = True
    cameras: list[str] = Field(default_factory=list)
    exclude_cameras: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    min_score: float = 0.0
    min_duration: float = 0.0
    max_duration: float = 0.0
    hours: list[int] = Field(default_factory=list)

    def to_filter(self) -> VideoFilter:
        return VideoFilter(**self.model_dump())


class SimulateIn(BaseModel):
    filter: FilterIn = Field(default_factory=FilterIn)
    keep_snapshots: bool = True
    keep_clean_copies: bool = False
    window_days: float = 7.0
    max_bytes: int | None = None


class HealthIn(BaseModel):
    many: int = Field(10, ge=1)
    percent: float = Field(1.0, ge=0, le=100)
    percent_min: int = Field(3, ge=1)
    burst: int = Field(3, ge=1)
    burst_minutes: float = Field(60.0, ge=1)


class FailuresIn(BaseModel):
    ids: list[int] | None = None       # None = todos


class ReviewIn(FailuresIn):
    reviewed: bool = True


class ConfigIn(BaseModel):
    retention_days_nas: int = Field(ge=1)
    retention_days_dropbox: int = Field(ge=0)
    max_bytes_nas: int = Field(gt=0)
    pre_padding: float = Field(ge=0)
    post_padding: float = Field(ge=0)
    settle_delay: float = Field(ge=0)
    keep_snapshots: bool = True
    keep_clean_copies: bool = False
    filter: FilterIn = Field(default_factory=FilterIn)
    health: HealthIn | None = None     # None = dejar los que hay
    language: str | None = None


class ScanIn(BaseModel):
    days: float = Field(0.0, ge=0)     # 0 = todo lo que Frigate conserve
    since_gap: bool = False


class RecoverIn(BaseModel):
    id: int


class PurgeIn(BaseModel):
    apply: bool = False


class LoginIn(BaseModel):
    password: str


class StarIn(BaseModel):
    starred: bool = True
    note: str = ""


class PasswordIn(BaseModel):
    current: str = ""
    new: str = ""


class LoginChangeIn(BaseModel):
    which: Literal["smb", "mqtt"]
    username: str = Field("", max_length=256)
    password: str = Field("", max_length=256)      # vacía = la que está guardada


class AuthUrlIn(BaseModel):
    app_key: str = Field(min_length=5)


class AuthCodeIn(BaseModel):
    app_key: str = Field(min_length=5)
    code: str = Field(min_length=5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = cfgmod.load(_state["config_path"])
    backup.before_upgrade(cfg, _state["config_path"])      # antes de abrir la base
    svc = Service(cfg, workers=_state.get("workers", 3),
                  dry_run=_state.get("dry_run", False))
    svc.start()
    svc.store.set_state(backup.CLAVE, VERSION)
    _state["service"] = svc
    log.info("servicio arrancado, versión %s", VERSION)
    try:
        yield
    finally:
        svc.stop()
        _state["service"] = None


app = FastAPI(title="FrigateVault", lifespan=lifespan)


@app.middleware("http")
async def require_auth(request: Request, call_next):
    """Cierra todo salvo lo público.

    Incluye los ficheros de vídeo e imagen: proteger el panel y dejar los MP4
    accesibles sería teatro, bastaría con adivinar una URL.
    """
    svc = _state.get("service")
    if svc is None or not svc.cfg.auth_required:
        return await call_next(request)

    ruta = request.url.path
    if ruta in PUBLIC_PATHS or ruta.startswith("/static/login"):
        return await call_next(request)

    if sessions.valid(request.cookies.get(COOKIE)):
        return await call_next(request)

    if ruta.startswith("/api/"):
        return JSONResponse({"detail": tr("no autenticado")}, status_code=401)
    return FileResponse(os.path.join(WEB_DIR, "login.html"), status_code=401)


@app.get("/healthz")
def healthz() -> dict:
    """Señal de vida, sin datos. La usa el healthcheck del contenedor."""
    svc = _state.get("service")
    if svc is None:
        return {"ok": False}
    st = svc.status(fast=True)
    return {"ok": bool(st["mqtt"]["connected"]), "queue": st["queue"]}


@app.get("/api/auth")
def auth_status(request: Request) -> dict:
    svc = _state.get("service")
    requerida = bool(svc and svc.cfg.auth_required)
    return {
        "required": requerida,
        "authenticated": (not requerida) or sessions.valid(request.cookies.get(COOKIE)),
        "sessions": sessions.count,
    }


@app.post("/api/login")
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    import asyncio

    svc = service()
    if not svc.cfg.auth_required:
        return {"ok": True, "required": False}

    quien = request.client.host if request.client else "?"
    espera = throttle.delay_for(quien)
    if espera:
        # Retrasar en vez de bloquear: estorba a quien insiste y no deja fuera a
        # quien se equivocó dos veces.
        await asyncio.sleep(espera)

    if not verify_password(body.password, svc.cfg.password_hash):
        throttle.record_failure(quien)
        raise HTTPException(401, tr("contraseña incorrecta"))

    throttle.reset(quien)
    token = sessions.create()
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax",
                        max_age=30 * 86400, path="/")
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    sessions.revoke(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/password")
def set_password(body: PasswordIn, request: Request) -> dict:
    """Cambia la contraseña y cierra las demás sesiones.

    Cerrarlas es el sentido de cambiarla: si alguien tenía acceso, cambiarla sin
    revocar no le quita nada.
    """
    svc = service()
    if svc.cfg.auth_required and not verify_password(body.current, svc.cfg.password_hash):
        # 401 no: para el panel significa que la sesión caducó.
        raise HTTPException(403, tr("la contraseña actual no es correcta"))
    if body.new and len(body.new) < 6:
        raise HTTPException(400, tr("usa al menos seis caracteres"))

    svc.cfg.set_password(body.new, _state["config_path"])
    mio = request.cookies.get(COOKIE)
    sessions.revoke_all()
    if body.new and mio:
        sessions._sesiones[mio] = time.time() + 30 * 86400   # la propia se mantiene
    return {"ok": True, "required": svc.cfg.auth_required}


# -- estado y métricas -----------------------------------------------------

@app.get("/api/status")
def status() -> dict:
    svc = service()
    st = svc.status()
    d = svc.cfg.settings.archive_dir
    try:
        du = shutil.disk_usage(d)
        st["disk"] = {"free": du.free, "total": du.total, "used": du.used}
    except OSError:
        st["disk"] = None
    return st


@app.get("/api/metrics")
def metrics(days: float = Query(7.0, gt=0)) -> dict:
    svc = service()
    desde = time.time() - days * 86400
    with svc.store._lock:
        por_camara = svc.store.conn.execute(
            "SELECT e.camera camera, COUNT(DISTINCT e.event_id) eventos,"
            "       COUNT(DISTINCT CASE WHEN e.selected THEN e.event_id END) seleccionados,"
            "       COALESCE(SUM(f.size),0) bytes"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            "                                 AND f.nas_state='stored'"
            " WHERE e.start_time >= ? GROUP BY e.camera ORDER BY bytes DESC",
            (desde,)).fetchall()
        por_dia = svc.store.conn.execute(
            "SELECT date(e.start_time,'unixepoch','localtime') dia,"
            "       COUNT(DISTINCT e.event_id) eventos,"
            "       COALESCE(SUM(f.size),0) bytes"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            "                                 AND f.nas_state='stored'"
            " WHERE e.start_time >= ? GROUP BY dia ORDER BY dia", (desde,)).fetchall()
        motivos = svc.store.conn.execute(
            "SELECT reason, COUNT(*) n FROM events WHERE selected=0 AND start_time >= ?"
            " GROUP BY reason ORDER BY n DESC LIMIT 10", (desde,)).fetchall()
    return {
        "by_camera": [dict(r) for r in por_camara],
        "by_day": [dict(r) for r in por_dia],
        "skip_reasons": [dict(r) for r in motivos],
    }


def _jsonable(d: dict) -> dict:
    """`inf` no es JSON válido y se serializa como `null`, que en la interfaz se
    confunde con "no se sabe". Se marca aparte lo que no se alcanza nunca."""
    out = dict(d)
    for k in ("days_until_quota", "days_until_age", "days"):
        v = out.get(k)
        if v == float("inf"):
            out[k] = None
            out[k + "_unreachable"] = True
    return out


@app.get("/api/metrics/series")
def metrics_series(hours: float = Query(24.0, gt=0, le=720)) -> dict:
    """Series por hora para los gráficos del resumen.

    Se devuelven todas las horas del rango, incluidas las vacías: un hueco en el
    gráfico tiene que verse como un valle y no como una línea que se salta el
    tramo, o parece que no pasó nada cuando en realidad no se archivó nada.
    """
    import math

    svc = service()
    ahora = time.time()
    desde = ahora - hours * 3600
    with svc.store._lock:
        filas = svc.store.conn.execute(
            "SELECT CAST(e.start_time / 3600 AS INTEGER) h,"
            "       COUNT(DISTINCT e.event_id) eventos,"
            "       COALESCE(SUM(f.size),0) bytes"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            " WHERE e.start_time >= ? GROUP BY h ORDER BY h", (desde,)).fetchall()
    por_hora = {int(r["h"]): (r["eventos"], r["bytes"]) for r in filas}

    inicio = int(desde // 3600)
    fin = int(ahora // 3600)
    puntos = []
    for h in range(inicio, fin + 1):
        ev, by = por_hora.get(h, (0, 0))
        puntos.append({"t": h * 3600, "events": ev, "bytes": by})
    return {"hours": hours, "points": puntos}


@app.get("/api/metrics/cameras")
def metrics_cameras(days: float = Query(7.0, gt=0)) -> dict:
    """Reparto por cámara, con su ritmo de ocupación.

    El ritmo (bytes por hora archivados) es lo que deja comparar cámaras entre
    sí: una que ocupa mucho porque lleva más tiempo no es lo mismo que una que
    ocupa mucho por hora.
    """
    svc = service()
    ahora = time.time()
    desde = ahora - days * 86400
    with svc.store._lock:
        filas = svc.store.conn.execute(
            "SELECT e.camera camera,"
            "       COUNT(DISTINCT e.event_id) eventos,"
            "       COUNT(DISTINCT CASE WHEN e.selected THEN e.event_id END) con_video,"
            "       COALESCE(SUM(CASE WHEN f.nas_state='stored' THEN f.size ELSE 0 END),0) bytes,"
            "       COALESCE(SUM(CASE WHEN f.kind='video' AND f.nas_state='stored'"
            "                         THEN f.size ELSE 0 END),0) video_bytes,"
            "       MIN(e.start_time) primero, MAX(e.start_time) ultimo"
            "  FROM events e LEFT JOIN files f ON f.event_id = e.event_id"
            " WHERE e.start_time >= ? GROUP BY e.camera ORDER BY bytes DESC", (desde,)).fetchall()

    total = sum(r["bytes"] for r in filas) or 1
    # El ritmo se calcula sobre una ventana COMÚN a todas las cámaras, no sobre
    # el intervalo de actividad de cada una: dividir los bytes de una cámara
    # entre sus propios dos minutos de actividad da cifras absurdas y hace que
    # las cámaras no se puedan comparar entre sí, que es justo para lo que sirve
    # esta tabla.
    primero_global = min((r["primero"] for r in filas if r["primero"]), default=ahora)
    horas = max((ahora - max(primero_global, desde)) / 3600, 1 / 60)
    out = []
    for r in filas:
        out.append({
            "camera": r["camera"], "events": r["eventos"],
            "with_video": r["con_video"] or 0, "bytes": r["bytes"],
            "video_bytes": r["video_bytes"],
            "share": r["bytes"] / total,
            "bytes_per_hour": r["bytes"] / horas,
        })
    return {"cameras": out, "total_bytes": total, "days": days,
            "observed_hours": horas}


@app.get("/api/report")
def report(days: float = Query(7.0, gt=0, le=365), fmt: str = "json"):
    """Resumen del periodo. `fmt=text` para pegarlo en una notificación."""
    from fastapi.responses import PlainTextResponse

    from . import report as reportmod
    r = service().report(days)
    if fmt == "text":
        return PlainTextResponse(reportmod.as_text(r))
    return r


@app.get("/api/alerts")
def alerts() -> dict:
    svc = service()
    return {"active": svc.alerts.current, "history": svc.alerts.history[-50:]}


@app.get("/api/forecast")
def forecast() -> dict:
    return _jsonable(service().purger().forecast())


@app.post("/api/simulate")
def simulate(body: SimulateIn) -> dict:
    """Cuánto costaría archivar con estos filtros. No cambia nada."""
    svc = service()
    sim = svc.simulator()
    est = sim.estimate(body.filter.to_filter(), window_days=body.window_days,
                       keep_snapshots=body.keep_snapshots,
                       keep_clean=body.keep_clean_copies)
    tope = body.max_bytes or svc.cfg.max_bytes_nas
    usados = svc.store.totals()["bytes"]
    return _jsonable({
        "days_observed": est.days_observed,
        "sample_events": est.sample_events,
        "measured": est.measured,
        "events_per_day": est.events_per_day,
        "selected_per_day": est.selected_per_day,
        "video_bytes_per_day": est.video_bytes_per_day,
        "snapshot_bytes_per_day": est.snapshot_bytes_per_day,
        "total_bytes_per_day": est.total_bytes_per_day,
        "days_until_quota": est.days_until(tope, usados),
        "retention_days": svc.cfg.retention_days_nas,
        "quota_bytes": tope,
        "used_bytes": usados,
        "by_camera": est.by_camera,
    })


@app.get("/api/events")
def events(
    limit: int = Query(60, ge=1, le=200),
    cursor: str = "",
    order: str = Query("desc", pattern="^(asc|desc)$"),
    since: float | None = None,
    until: float | None = None,
    cameras: str = "",
    labels: str = "",
    min_duration: float = 0.0,
    max_duration: float = 0.0,
    hours: str = "",
    with_video: bool | None = None,
    with_gaps: bool | None = None,
    starred: bool | None = None,
) -> dict:
    """Una página de eventos filtrada.

    Se pagina por cursor, no por número de página: con cientos de miles de filas
    `OFFSET` hace que las páginas del fondo tarden cientos de veces más.
    """
    lista = lambda s: [x.strip() for x in s.split(",") if x.strip()]
    f = browsemod.Filters(
        since=since, until=until,
        cameras=lista(cameras), labels=lista(labels),
        min_duration=min_duration, max_duration=max_duration,
        hours=[int(h) for h in lista(hours) if h.lstrip("-").isdigit()],
        with_video=with_video, with_gaps=with_gaps, starred=starred)
    return browsemod.query(service().store, f, limit=limit, cursor=cursor, order=order)


@app.get("/api/events/counts")
def events_counts(
    since: float | None = None, until: float | None = None,
    cameras: str = "", labels: str = "",
    min_duration: float = 0.0, max_duration: float = 0.0, hours: str = "",
    with_video: bool | None = None, with_gaps: bool | None = None,
    starred: bool | None = None,
) -> dict:
    """Cuántos coinciden. Aparte de la lista porque contar es caro."""
    lista = lambda s: [x.strip() for x in s.split(",") if x.strip()]
    f = browsemod.Filters(
        since=since, until=until, cameras=lista(cameras), labels=lista(labels),
        min_duration=min_duration, max_duration=max_duration,
        hours=[int(h) for h in lista(hours) if h.lstrip("-").isdigit()],
        with_video=with_video, with_gaps=with_gaps, starred=starred)
    return browsemod.counts(service().store, f)


@app.post("/api/events/retry")
def events_retry() -> dict:
    """Reintenta los eventos abandonados.

    Va **antes** que `/api/events/{event_id}`: FastAPI resuelve en orden de
    definición, y si la ruta con parámetro fuera primero se tragaría la palabra
    "retry" como si fuera un identificador.
    """
    svc = service()
    n = svc.retry_failures(dest="nas")
    svc.tick()
    return {"requeued": n}


@app.get("/api/failures")
def failures(limit: int = Query(200, ge=1, le=1000)) -> dict:
    """Lo que no se pudo sincronizar tras agotar los reintentos."""
    svc = service()
    items = [f | {"dest_title": TITLES.get(f["dest"], "NAS")}
             for f in svc.store.list_failures(limit=limit)]
    return {"items": items,
            "stats": svc.store.failure_stats(
                burst_window=svc.cfg.health.burst_minutes * 60)}


@app.post("/api/failures/retry")
def failures_retry(body: FailuresIn) -> dict:
    """Los devuelve a la cola. Siguen en la lista hasta que sincronicen."""
    svc = service()
    n = svc.retry_failures(body.ids)
    svc.tick()
    return {"requeued": n}


@app.post("/api/failures/review")
def failures_review(body: ReviewIn) -> dict:
    """Los da por vistos: apaga la advertencia, no los da por sincronizados."""
    svc = service()
    n = svc.store.review_failures(body.ids, reviewed=body.reviewed)
    svc.tick()
    return {"changed": n}


@app.post("/api/failures/dismiss")
def failures_dismiss(body: FailuresIn) -> dict:
    """Quita de la lista los revisados, sin darlos por sincronizados."""
    svc = service()
    n = svc.store.dismiss_failures(body.ids)
    svc.tick()
    return {"changed": n}


@app.get("/api/events/{event_id}")
def event_detail(event_id: str) -> dict:
    """Un evento con sus ficheros. Lo usa el enlace directo."""
    svc = service()
    with svc.store._lock:
        e = svc.store.conn.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if e is None:
            raise HTTPException(404, tr("no existe ese evento"))
        fs = svc.store.conn.execute(
            "SELECT id, kind, rel_path, size, gaps, gap_seconds, nas_state, dbx_state"
            "  FROM files WHERE event_id = ?", (event_id,)).fetchall()
    d = dict(e)
    d["starred"] = bool(e["starred"])
    d["selected"] = bool(e["selected"])
    d["duration"] = (e["end_time"] or e["start_time"]) - e["start_time"]
    d["files"] = [dict(r) for r in fs]
    for r in fs:
        if r["kind"] == "video":
            d["video_id"] = r["id"]
            d["gaps"] = r["gaps"]
            d["gap_seconds"] = r["gap_seconds"]
        elif r["kind"] == "snapshot":
            d["snapshot_id"] = r["id"]
    return d


@app.post("/api/events/{event_id}/star")
def star_event(event_id: str, body: StarIn) -> dict:
    """Marca un evento para que la purga no lo toque.

    Se avisa si lo marcado empieza a comerse el tope: marcarlo todo equivale a
    desactivar la retención, y conviene enterarse antes de que el disco decida.
    """
    svc = service()
    if not svc.store.set_starred(event_id, body.starred, body.note):
        raise HTTPException(404, tr("no existe ese evento"))
    st = svc.store.starred_stats()
    tope = svc.cfg.max_bytes_nas or 1
    st["share_of_quota"] = st["bytes"] / tope
    st["warning"] = (tr("lo marcado ya ocupa una parte importante del tope")
                     if st["bytes"] > tope * 0.25 else "")
    return {"ok": True, "starred": body.starred, "stats": st}


@app.get("/api/starred/stats")
def starred_stats() -> dict:
    svc = service()
    st = svc.store.starred_stats()
    st["share_of_quota"] = st["bytes"] / (svc.cfg.max_bytes_nas or 1)
    return st


# -- servir el archivo -----------------------------------------------------

MIMES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webp": "image/webp", ".png": "image/png"}


def _media(file_id: int):
    svc = service()
    try:
        return mediamod.resolve(svc.store, file_id, svc.cfg.settings.archive_dir)
    except mediamod.NotFound as e:
        raise HTTPException(404, str(e))
    except mediamod.Unsafe as e:
        log.error("ruta insegura pedida: %s", e)
        raise HTTPException(403, tr("ruta no permitida"))


@app.get("/api/media/{file_id}")
def media(file_id: int) -> FileResponse:
    """Sirve el fichero. `FileResponse` responde a `Range` con 206, que es lo
    que permite saltar por el vídeo sin descargarlo entero."""
    full, fila = _media(file_id)
    ext = os.path.splitext(full)[1].lower()
    return FileResponse(full, media_type=MIMES.get(ext, "application/octet-stream"),
                        headers={"Accept-Ranges": "bytes",
                                 "Cache-Control": "private, max-age=86400"})


@app.get("/api/media/{file_id}/download")
def media_download(file_id: int) -> FileResponse:
    full, fila = _media(file_id)
    ext = os.path.splitext(full)[1].lower()
    return FileResponse(full, media_type=MIMES.get(ext, "application/octet-stream"),
                        filename=mediamod.download_name(fila))


@app.get("/api/thumb/{file_id}")
def thumb(file_id: int) -> FileResponse:
    """Miniatura del fichero, generada la primera vez que se pide."""
    svc = service()
    full, fila = _media(file_id)
    try:
        destino = svc.thumbs.get(file_id, full)
    except mediamod.NotFound as e:
        raise HTTPException(422, str(e))
    return FileResponse(destino, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=604800"})


@app.get("/api/thumbs/stats")
def thumbs_stats() -> dict:
    return service().thumbs.stats()


@app.get("/api/cameras")
def cameras() -> dict:
    svc = service()
    with svc.store._lock:
        filas = svc.store.conn.execute(
            "SELECT DISTINCT camera FROM events ORDER BY camera").fetchall()
    return {"cameras": [r["camera"] for r in filas]}


# -- configuración ---------------------------------------------------------

def _config_out(cfg) -> dict:
    """La configuración tal como la ve el panel. Sin contraseñas."""
    return {
        "retention_days_nas": cfg.retention_days_nas,
        "retention_days_dropbox": cfg.retention_days_cloud,
        "max_bytes_nas": cfg.max_bytes_nas,
        "pre_padding": cfg.settings.pre_padding,
        "post_padding": cfg.settings.post_padding,
        "settle_delay": cfg.settings.settle_delay,
        "keep_snapshots": cfg.settings.keep_snapshots,
        "keep_clean_copies": cfg.settings.keep_clean_copies,
        "health": cfg.health.as_dict(),
        "language": cfg.language,
        "languages": i18n.available(),
        "archive_dir": cfg.settings.archive_dir,
        "frigate_root": cfg.settings.frigate_root,
        "smb_host": cfg.smb.host,
        "smb_share": cfg.smb.share,
        "smb_user": cfg.smb.username,
        "mqtt_host": cfg.mqtt.host,
        "mqtt_user": cfg.mqtt.username,
        "password_set": cfg.auth_required,
        "mqtt_topic": cfg.mqtt.topic,
        "filter": {
            "enabled": cfg.video_filter.enabled,
            "cameras": cfg.video_filter.cameras,
            "exclude_cameras": cfg.video_filter.exclude_cameras,
            "labels": cfg.video_filter.labels,
            "min_score": cfg.video_filter.min_score,
            "min_duration": cfg.video_filter.min_duration,
            "max_duration": cfg.video_filter.max_duration,
            "hours": cfg.video_filter.hours,
        },
    }


@app.get("/api/config")
def get_config() -> dict:
    return _config_out(service().cfg)


@app.put("/api/config")
def put_config(body: ConfigIn) -> dict:
    """Guarda la configuración y la aplica en caliente.

    La regla de que Dropbox retenga menos que el NAS se valida aquí y no solo en
    la interfaz: es lo que permite que el NAS purgue sin poder dejar huérfano
    nada que solo estuviera en la nube.
    """
    svc = service()
    if body.retention_days_dropbox >= body.retention_days_nas:
        raise HTTPException(400, tr("la retención de Dropbox ({0} d) debe ser menor que la del NAS "
                                    "({1} d)",
                                    body.retention_days_dropbox, body.retention_days_nas))
    if body.language and body.language not in i18n.available():
        raise HTTPException(400, tr("idioma desconocido: {0}", body.language))

    ruta = _state["config_path"]
    with open(ruta) as f:
        raw = json.load(f)
    raw.setdefault("retention", {}).update({
        "nas_days": body.retention_days_nas,
        "dropbox_days": body.retention_days_dropbox,
        "max_bytes_nas": body.max_bytes_nas,
    })
    raw.setdefault("settings", {}).update({
        "pre_padding": body.pre_padding, "post_padding": body.post_padding,
        "settle_delay": body.settle_delay, "keep_snapshots": body.keep_snapshots,
        "keep_clean_copies": body.keep_clean_copies,
    })
    raw["filter"] = body.filter.model_dump()
    if body.health:
        raw["health"] = body.health.model_dump()
    if body.language:
        raw["language"] = body.language

    cfgmod.write(raw, ruta)

    # Aplicar en caliente, sin reiniciar el servicio ni perder la cola.
    cfg = svc.cfg
    # Cambiar la contraseña reescribe el fichero a partir de esto: si se quedara
    # con lo leído al arrancar, desharía lo que se acaba de guardar.
    cfg._raw = raw
    if body.health:
        # En el mismo objeto, que es el que tienen los avisos.
        cfg.health.__dict__.update(body.health.model_dump())
    if body.language and body.language != cfg.language:
        cfg.language = i18n.set_language(body.language)
        if svc.ha:
            svc.ha.announced = False       # vuelve a anunciar los nombres
    cfg.retention_days_nas = body.retention_days_nas
    cfg.retention_days_cloud = body.retention_days_dropbox
    cfg.max_bytes_nas = body.max_bytes_nas
    cfg.settings.pre_padding = body.pre_padding
    cfg.settings.post_padding = body.post_padding
    cfg.settings.settle_delay = body.settle_delay
    cfg.settings.keep_snapshots = body.keep_snapshots
    cfg.settings.keep_clean_copies = body.keep_clean_copies
    nuevo = body.filter.to_filter()
    cfg.video_filter.__dict__.update(nuevo.__dict__)
    return _config_out(cfg)


@app.put("/api/connection")
def put_connection(body: LoginChangeIn) -> dict:
    """Usuario y contraseña de la carpeta de Frigate o de MQTT, probados antes."""
    svc = service()
    usuario = body.username.strip()
    if body.which == "smb" and not usuario:
        raise HTTPException(400, tr("falta el usuario"))
    try:
        svc.set_login(body.which, usuario, body.password, _state["config_path"])
    except (SmbError, MqttError) as e:
        raise HTTPException(400, tr("no se guardó nada: {0}", e))
    return _config_out(svc.cfg)


# -- recuperar lo que falta ------------------------------------------------

@app.post("/api/recover/scan")
def recover_scan(body: ScanIn) -> dict:
    """Qué tiene Frigate que aquí falte. No trae nada."""
    try:
        return service().scan_missing(days=body.days, since_gap=body.since_gap)
    except FrigateDbError as e:
        raise HTTPException(502, str(e))


@app.post("/api/recover")
def recover(body: RecoverIn) -> dict:
    try:
        return {"queued": service().recover(body.id)}
    except StalePlan:
        raise HTTPException(409, tr("vuelve a mirar qué falta antes de recuperar"))


@app.post("/api/disk/accept")
def disk_accept() -> dict:
    """Dar por bueno el disco que hay: se cambió a propósito."""
    svc = service()
    try:
        svc.disk.accept()
    except OSError as e:
        raise HTTPException(500, str(e))
    svc.nas_probe.run()
    svc.tick()
    return svc.nas_probe.as_dict()


# -- purga -----------------------------------------------------------------

@app.post("/api/purge")
def purge(body: PurgeIn) -> dict:
    """Simula por defecto. Solo borra si se pide explícitamente."""
    svc = service()
    if body.apply and not svc.nas_probe.run():
        raise HTTPException(503, tr("el NAS no responde ({0})", svc.nas_probe.error))
    p = svc.purger()
    plan = p.plan()
    salida = {
        "planned": len(plan.doomed),
        "bytes": plan.bytes_freed,
        "by_reason": plan.by_reason,
        "unsafe": len(plan.unsafe),
        "missing": len(plan.missing),
        "cutoff": plan.cutoff,
        "sample": [{"path": d.row.rel_path, "reason": d.reason,
                    "event_time": d.row.event_time, "size": d.row.size}
                   for d in plan.doomed[:20]],
        "applied": False,
    }
    if body.apply:
        res = p.execute(plan, dry_run=False)
        salida.update({"applied": True, "deleted": res.deleted,
                       "bytes_freed": res.bytes_freed, "errors": res.errors,
                       "dirs_removed": res.dirs_removed})
    return salida


@app.get("/api/reconcile")
def reconcile() -> dict:
    r = service().purger().reconcile()
    r["orphans"] = r["orphans"][:50]
    r["ghosts"] = r["ghosts"][:50]
    return r


# -- Dropbox ---------------------------------------------------------------

@app.get("/api/dropbox/status")
def dropbox_status() -> dict:
    svc = service()
    st = svc.cloud.status()
    st["last_upload"] = svc.last_upload
    st["enabled"] = svc.cfg.cloud_enabled
    st["app_key_configured"] = bool(svc.cfg.dropbox_app_key or svc.dropbox.tokens.app_key)
    return st


@app.post("/api/dropbox/auth-url")
def dropbox_auth_url(body: AuthUrlIn) -> dict:
    """Empieza la autorización con PKCE.

    Se usa PKCE y no el flujo con secreto de aplicación: un secreto metido en un
    contenedor doméstico no es un secreto, y aquí no hace falta. El `verifier` se
    queda en memoria hasta que el usuario traiga el código.
    """
    svc = service()
    verifier, challenge = pkce_pair()
    svc.pkce_verifier = verifier
    return {"url": authorize_url(body.app_key.strip(), challenge)}


@app.post("/api/dropbox/authorize")
def dropbox_authorize(body: AuthCodeIn) -> dict:
    svc = service()
    if not svc.pkce_verifier:
        raise HTTPException(400, tr("pide primero el enlace de autorización"))
    try:
        svc.dropbox.exchange_code(body.app_key.strip(), body.code, svc.pkce_verifier)
    except DropboxAuthError as e:
        raise HTTPException(400, str(e))
    svc.pkce_verifier = ""
    try:
        cuenta = svc.dropbox.account()
        svc.dropbox.tokens.account = cuenta.get("email") or cuenta.get("account_id", "")
        svc.dropbox.store.save(svc.dropbox.tokens)
    except DropboxError:
        pass
    svc.cloud.needs_authorization = False
    return svc.cloud.status()


@app.post("/api/dropbox/forget")
def dropbox_forget() -> dict:
    svc = service()
    svc.dropbox.forget()
    return {"configured": False}


@app.post("/api/dropbox/retry")
def dropbox_retry() -> dict:
    """Devuelve a la cola lo que se había dado por imposible."""
    svc = service()
    n = svc.retry_failures(dest="dropbox")
    svc.tick()
    return {"requeued": n}


@app.post("/api/dropbox/upload-now")
def dropbox_upload_now() -> dict:
    svc = service()
    if not svc.dropbox.configured:
        raise HTTPException(400, tr("Dropbox no está autorizado"))
    svc.cloud.retention_days = svc.cfg.retention_days_cloud
    r = svc.cloud.upload_batch(limit=25)
    return {"uploaded": r.uploaded, "bytes": r.bytes, "skipped": r.skipped,
            "failed": r.failed, "errors": r.errors[:5],
            "paused_until": r.paused_until}


@app.post("/api/dropbox/purge")
def dropbox_purge(body: PurgeIn) -> dict:
    svc = service()
    svc.cloud.retention_days = svc.cfg.retention_days_cloud
    # Borrar miles lleva más de lo que aguanta una petición web: aquí se cuenta y
    # se encarga, y lo hace el ciclo de Dropbox por lotes.
    r = svc.cloud.purge(dry_run=True)
    if body.apply:
        svc.cloud_purge_now.set()
    return {"deleted": r.deleted, "bytes": r.bytes, "errors": r.errors[:5],
            "applied": body.apply}


# -- navegador del share ---------------------------------------------------

@app.get("/api/browse")
def browse(path: str = "") -> dict:
    """Recorre el share de Frigate para elegir carpeta sin teclear rutas a ciegas."""
    svc = service()
    try:
        entradas = svc.smb.scandir(path, missing_ok=False)
    except SmbError as e:
        raise HTTPException(404, str(e))
    dirs = sorted((e.name for e in entradas if e.is_dir), key=str.lower)
    files = sorted(((e.name, e.size) for e in entradas if not e.is_dir),
                   key=lambda x: x[0].lower())
    return {
        "path": path,
        "parent": path.rsplit("/", 1)[0] if "/" in path else ("" if path else None),
        "dirs": dirs,
        "files": [{"name": n, "size": s} for n, s in files[:200]],
        "truncated": len(files) > 200,
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/i18n.js")
def i18n_js() -> Response:
    """Los textos del panel. Público porque la pantalla de entrada también los usa."""
    datos = json.dumps({"lang": i18n.language(), "texts": i18n.texts()}, ensure_ascii=False)
    with open(os.path.join(WEB_DIR, "i18n.js"), encoding="utf-8") as f:
        return Response(f"const FV_I18N = {datos};\n{f.read()}",
                        media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


@app.get("/icon.svg")
def icon() -> FileResponse:
    """El icono de la app. ZimaOS lo pide como URL para su pantalla principal."""
    return FileResponse(os.path.join(WEB_DIR, "icon.svg"), media_type="image/svg+xml")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    return FileResponse(os.path.join(WEB_DIR, "icon.svg"), media_type="image/svg+xml")


if os.path.isdir(WEB_DIR):
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
