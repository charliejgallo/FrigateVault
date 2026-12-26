"""Interfaz de línea de órdenes de la fase 1.

Todo lo que escribe admite `--dry-run`, porque la primera vez que esto se apunta
a un archivo de verdad conviene ver qué haría antes de que lo haga.
"""

from __future__ import annotations

import argparse
import itertools
import logging
import os
import queue
import shutil
import sys
import threading
import time

from . import config as cfgmod
from . import db as dbm
from .mqtt import Event, EventListener
from .pipeline import Pipeline
from .retention import Purger
from .smb import SmbClient

log = logging.getLogger("frigatevault")


def _human(n: float) -> str:
    # Base 1024 con las etiquetas que le corresponden: mezclar "GB" decimal con
    # divisiones por 1024 son 300 GB de diferencia en un tope de 3 TB.
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PiB"


def cmd_check(args) -> int:
    cfg = cfgmod.load(args.config)
    fallos = 0

    for problema in cfg.validate():
        print(f"  CONFIG  {problema}")
        fallos += 1

    print(f"ffmpeg    {'ok' if shutil.which('ffmpeg') else 'NO ENCONTRADO'}")
    fallos += 0 if shutil.which("ffmpeg") else 1
    print(f"ffprobe   {'ok' if shutil.which('ffprobe') else 'NO ENCONTRADO'}")
    fallos += 0 if shutil.which("ffprobe") else 1

    try:
        with SmbClient(cfg.smb) as smb:
            dias = sorted(smb.listdir(f"{cfg.settings.frigate_root}/recordings"))
            clips_ok = smb.exists(f"{cfg.settings.frigate_root}/clips")
            print(f"SMB       ok — {len(dias)} días de recordings "
                  f"({dias[0]} .. {dias[-1]}), clips/ {'ok' if clips_ok else 'AUSENTE'}")
    except Exception as e:  # noqa: BLE001
        print(f"SMB       FALLO: {e}")
        fallos += 1

    destino = cfg.settings.archive_dir
    if os.path.isdir(destino):
        libre = shutil.disk_usage(destino).free
        print(f"destino   ok — {destino} ({_human(libre)} libres)")
    else:
        print(f"destino   NO EXISTE: {destino}")
        fallos += 1

    recibidos = {"n": 0}
    try:
        lis = EventListener(cfg.mqtt, lambda ev: recibidos.__setitem__("n", recibidos["n"] + 1))
        lis.start()
        if lis.wait_connected(10):
            time.sleep(args.mqtt_wait)
            print(f"MQTT      ok — {lis.messages} mensajes, {lis.events} eventos "
                  f"cerrados en {args.mqtt_wait}s")
        else:
            print("MQTT      FALLO: no se pudo conectar")
            fallos += 1
        lis.stop()
    except Exception as e:  # noqa: BLE001
        print(f"MQTT      FALLO: {e}")
        fallos += 1

    print()
    print("todo correcto" if not fallos else f"{fallos} problema(s)")
    return 1 if fallos else 0


def _pipeline(cfg, dry_run: bool):
    os.makedirs(os.path.dirname(cfg.db_path) or ".", exist_ok=True)
    store = dbm.Store(cfg.db_path)
    smb = SmbClient(cfg.smb)
    smb.connect()
    cfg.settings.dry_run = dry_run
    return smb, store, Pipeline(smb, store, cfg.video_filter, cfg.settings)


def _report(out) -> None:
    marca = "SALTA" if out.skipped else ("ERROR" if out.error else "ok   ")
    detalle = out.skipped or out.error or f"{len(out.archived)} fichero(s), {_human(out.bytes)}"
    aviso = f"  [{out.gaps} hueco(s)]" if out.gaps else ""
    print(f"  {marca} {out.camera:12s} {detalle}{aviso}")
    for a in out.archived:
        print(f"          -> {a}")


def cmd_watch(args) -> int:
    cfg = cfgmod.load(args.config)
    for problema in cfg.validate():
        print(f"config: {problema}", file=sys.stderr)
        return 2
    smb, store, pipe = _pipeline(cfg, args.dry_run)

    # El callback de MQTT no puede procesar: cada evento tarda unos segundos
    # (descargar segmentos y llamar a ffmpeg) y mientras tanto no se reciben
    # mensajes. Además la conexión SQLite pertenece al hilo que la abrió. Así que
    # el callback solo encola y unos trabajadores hacen el trabajo.
    # Cola por prioridad de "listo a las": un evento no se ensambla hasta que
    # Frigate ha tenido tiempo de escribir los segmentos que lo cubren.
    cola: queue.PriorityQueue = queue.PriorityQueue(maxsize=args.queue_size)
    orden = itertools.count()   # desempate estable; Event no es comparable
    contadores = {"procesados": 0, "descartados": 0, "errores": 0, "bytes": 0}
    lock = threading.Lock()
    parar = threading.Event()

    def on_event(ev: Event) -> None:
        try:
            cola.put_nowait((pipe.ready_at(ev), next(orden), ev))
        except queue.Full:
            with lock:
                contadores["descartados"] += 1
            log.warning("cola llena: se descarta %s (el archivado no da abasto)", ev.event_id)

    def trabajador() -> None:
        while not parar.is_set():
            try:
                listo, n, ev = cola.get(timeout=0.5)
            except queue.Empty:
                continue
            espera = listo - time.time()
            if espera > 0:
                # Aún no toca: devolver a la cola y esperar un poco. Al ser cola
                # de prioridad, el primero siempre es el más urgente.
                cola.put((listo, n, ev))
                cola.task_done()
                parar.wait(min(espera, 1.0))
                continue
            try:
                t0 = time.time()
                out = pipe.process(ev)
                dt = time.time() - t0
                with lock:
                    contadores["procesados"] += 1
                    contadores["bytes"] += out.bytes
                    if out.error:
                        contadores["errores"] += 1
                    print(f"[{time.strftime('%H:%M:%S')}] {ev.event_id} ({dt:.1f}s, "
                          f"cola={cola.qsize()})")
                    _report(out)
            except Exception:  # noqa: BLE001 - un evento no puede tumbar al trabajador
                with lock:
                    contadores["errores"] += 1
                log.exception("fallo procesando %s", ev.event_id)
            finally:
                cola.task_done()

    hilos = [threading.Thread(target=trabajador, daemon=True, name=f"worker-{i}")
             for i in range(args.workers)]
    for h in hilos:
        h.start()

    lis = EventListener(cfg.mqtt, on_event)
    lis.start()
    if not lis.wait_connected(15):
        print("no se pudo conectar al broker MQTT", file=sys.stderr)
        parar.set()
        return 1
    modo = "SIMULACIÓN (no escribe nada)" if args.dry_run else "archivando"
    print(f"escuchando {cfg.mqtt.topic} — {modo}, {args.workers} trabajador(es), "
          f"reposo de {cfg.settings.settle_delay:.0f}s. Ctrl-C para parar.\n")
    try:
        fin = (time.time() + args.seconds) if args.seconds else None
        while fin is None or time.time() < fin:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\ninterrumpido")
    finally:
        lis.stop()
        parar.set()
        for h in hilos:
            h.join(timeout=30)
        smb.close()
        store.close()

    print(f"\nmensajes MQTT     : {lis.messages}")
    print(f"eventos cerrados  : {lis.events}")
    print(f"procesados        : {contadores['procesados']}")
    print(f"archivado         : {_human(contadores['bytes'])}")
    print(f"errores           : {contadores['errores']}")
    if contadores["descartados"]:
        print(f"DESCARTADOS       : {contadores['descartados']} "
              f"(la cola se llenó: sube --workers o aprieta los filtros)")
    return 0


def cmd_stats(args) -> int:
    cfg = cfgmod.load(args.config)
    with dbm.Store(cfg.db_path) as store:
        t = store.totals()
        print(f"ficheros almacenados : {t['files']}")
        print(f"espacio ocupado      : {_human(t['bytes'])}")
        if t["oldest"]:
            print(f"más antiguo          : {time.strftime('%Y-%m-%d %H:%M', time.localtime(t['oldest']))}")
            print(f"más reciente         : {time.strftime('%Y-%m-%d %H:%M', time.localtime(t['newest']))}")
        pend = len(store.pending_events(10_000))
        print(f"eventos sin procesar : {pend}")
        cur = store.conn.execute(
            "SELECT camera, COUNT(*) n, COALESCE(SUM(f.size),0) b FROM events e"
            " LEFT JOIN files f ON f.event_id=e.event_id GROUP BY camera ORDER BY b DESC")
        filas = cur.fetchall()
        if filas:
            print("\npor cámara:")
            for r in filas:
                print(f"  {r['camera']:14s} {r['n']:6d} eventos  {_human(r['b'])}")
    return 0



def _fmt_dias(d: float) -> str:
    if d == float("inf"):
        return "nunca (a este ritmo)"
    if d > 730:
        return f"{d/365:.1f} años"
    return f"{d:.0f} días"


def cmd_forecast(args) -> int:
    cfg = cfgmod.load(args.config)
    with dbm.Store(cfg.db_path) as store:
        p = Purger(store, cfg.settings.archive_dir,
                   retention_days=cfg.retention_days_nas, max_bytes=cfg.max_bytes_nas)
        f = p.forecast(daily_bytes=args.daily_gib * 1024**3 if args.daily_gib else None)

        print(f"ocupado           : {_human(f['used_bytes'])} de {_human(f['quota_bytes'])} "
              f"({100*f['used_bytes']/f['quota_bytes']:.1f} %)")
        print(f"ritmo             : {_human(f['daily_bytes'])}/día")
        print(f"retención por tiempo : {f['retention_days']} días  "
              f"-> vence en {_fmt_dias(f['days_until_age'])}")
        print(f"tope de espacio      : {_human(f['quota_bytes'])}  "
              f"-> se llena en {_fmt_dias(f['days_until_quota'])}")
        print()
        # Sin esto, configurar 180 días con un tope que se llena en 48 no
        # significa nada, y no hay forma de saberlo hasta que el disco revienta.
        print(f"MANDA EL {f['binding'].upper()}: la purga empezará en "
              f"{_fmt_dias(f['days'])}")
        if f["binding"] == "espacio" and f["days_until_age"] > f["days_until_quota"] * 2:
            print(f"  (la retención de {f['retention_days']} días no se alcanzará nunca "
                  f"con este tope: sube el tope o aprieta los filtros)")
    return 0


def cmd_dropbox(args) -> int:
    """Autorización y cola de Dropbox desde la consola."""
    from .dropbox import (DropboxAuthError, DropboxClient, TokenStore,
                          authorize_url, pkce_pair)
    from .dropbox_sync import DropboxSync

    cfg = cfgmod.load(args.config)
    cliente = DropboxClient(TokenStore(cfg.dropbox_tokens_path))
    with dbm.Store(cfg.db_path) as store:
        sync = DropboxSync(store, cliente, archive_dir=cfg.settings.archive_dir,
                           remote_root=cfg.dropbox_remote_root,
                           retention_days=cfg.retention_days_dropbox)

        if args.accion == "auth":
            key = args.app_key or cfg.dropbox_app_key
            if not key:
                print("hace falta --app-key (créala en dropbox.com/developers/apps,\n"
                      "  Scoped access + App folder, con files.content.write y .read).",
                      file=sys.stderr)
                return 2
            verifier, challenge = pkce_pair()
            print("1. Abre este enlace y autoriza:\n")
            print(f"   {authorize_url(key, challenge)}\n")
            print("2. Pega aquí el código que te dé Dropbox:")
            code = input("   código: ").strip()
            try:
                cliente.exchange_code(key, code, verifier)
            except DropboxAuthError as e:
                print(f"no se pudo autorizar: {e}", file=sys.stderr)
                return 1
            try:
                cuenta = cliente.account()
                cliente.tokens.account = cuenta.get("email", "")
                cliente.store.save(cliente.tokens)
                print(f"\nautorizado como {cliente.tokens.account}")
            except Exception:  # noqa: BLE001
                print("\nautorizado")
            return 0

        st = sync.status()
        if args.accion == "status":
            print(f"autorizado : {'sí' if st['configured'] else 'no'}"
                  + (f" ({st['account']})" if st['account'] else ""))
            print(f"carpeta    : {st['remote_root']}")
            print(f"retención  : {st['retention_days']} días")
            print(f"en la cola : {st['pending']}"
                  + (f"  ({st['stuck']} atascados)" if st['stuck'] else ""))
            print(f"subido     : {st['files']} ficheros, {_human(st['bytes'])}")
            if st.get("space"):
                print(f"espacio    : {_human(st['space']['used'])} de "
                      f"{_human(st['space']['allocated'])}")
            if st["last_error"]:
                print(f"último error: {st['last_error']}")
            return 0

        if not st["configured"]:
            print("Dropbox no está autorizado. Ejecuta: dropbox auth --app-key ...",
                  file=sys.stderr)
            return 1

        if args.accion == "upload":
            r = sync.upload_batch(limit=args.limit)
            print(f"subidos {r.uploaded} ({_human(r.bytes)}), {r.skipped} omitidos, "
                  f"{r.failed} con error")
            for e in r.errors[:5]:
                print(f"  {e}")
            if r.paused_until:
                print(f"  Dropbox pidió esperar hasta "
                      f"{time.strftime('%H:%M:%S', time.localtime(r.paused_until))}")
        elif args.accion == "purge":
            r = sync.purge(dry_run=not args.apply)
            que = "borrados" if args.apply else "se borrarían"
            print(f"{que} {r.deleted} ficheros de Dropbox ({_human(r.bytes)})")
            if not args.apply and r.deleted:
                print("simulación: añade --apply para ejecutarlo")
        elif args.accion == "retry":
            n = store.retry_failures(dest="dropbox")
            print(f"{n} fichero(s) devueltos a la cola")
    return 0


def cmd_password(args) -> int:
    """Pone o quita la contraseña del panel."""
    import getpass

    cfg = cfgmod.load(args.config)
    if args.clear:
        cfg.set_password("", args.config)
        print("contraseña quitada: el panel queda abierto")
        return 0
    clave = args.password or getpass.getpass("Contraseña nueva: ")
    if len(clave) < 6:
        print("usa al menos seis caracteres", file=sys.stderr)
        return 2
    cfg.set_password(clave, args.config)
    print("contraseña establecida. Reinicia el servicio para que la aplique.")
    return 0


def cmd_serve(args) -> int:
    """Arranca el panel web, con el archivado corriendo en el mismo proceso."""
    import uvicorn

    from . import api as apimod

    apimod._state["config_path"] = args.config
    apimod._state["workers"] = args.workers
    apimod._state["dry_run"] = args.dry_run
    print(f"panel en http://{args.host}:{args.port}"
          + ("  (SIMULACIÓN: no se escribe nada)" if args.dry_run else ""))
    uvicorn.run(apimod.app, host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_reconcile(args) -> int:
    cfg = cfgmod.load(args.config)
    with dbm.Store(cfg.db_path) as store:
        p = Purger(store, cfg.settings.archive_dir,
                   retention_days=cfg.retention_days_nas, max_bytes=cfg.max_bytes_nas)
        r = p.reconcile()
        print(f"en disco    : {r['on_disk']} ficheros, {_human(r['disk_bytes'])}")
        print(f"registrados : {r['registered']} ficheros, {_human(r['registered_bytes'])}")
        if r["orphans"]:
            print(f"\nHUÉRFANOS   : {len(r['orphans'])} fichero(s), {_human(r['orphan_bytes'])}")
            print("  Ocupan espacio que el purgador NO puede reclamar, porque solo borra")
            print("  lo que tiene registrado. Adóptalos con --adopt para que entren en la")
            print("  retención normal.")
            for h in r["orphans"][:args.list]:
                print(f"    {h}")
            if len(r["orphans"]) > args.list:
                print(f"    ... y {len(r['orphans'])-args.list} más")
        if r["ghosts"]:
            print(f"\nFANTASMAS   : {len(r['ghosts'])} registro(s) sin fichero en disco")
            for g in r["ghosts"][:args.list]:
                print(f"    {g}")
        if not r["orphans"] and not r["ghosts"]:
            print("\ndisco y registro coinciden")
            return 0
        if args.adopt and r["orphans"]:
            n = p.adopt(r["orphans"])
            print(f"\nadoptados: {n} fichero(s); ya entran en la retención")
    return 0


def cmd_purge(args) -> int:
    cfg = cfgmod.load(args.config)
    for problema in cfg.validate():
        print(f"config: {problema}", file=sys.stderr)
        return 2

    with dbm.Store(cfg.db_path) as store:
        p = Purger(store, cfg.settings.archive_dir,
                   retention_days=args.days or cfg.retention_days_nas,
                   max_bytes=int(args.max_gib * 1024**3) if args.max_gib else cfg.max_bytes_nas)
        plan = p.plan()

        print(f"archivo    : {plan.archive_dir}")
        print(f"ocupado    : {_human(plan.total_bytes)} de {_human(plan.quota_bytes)}")
        print(f"corte      : anterior a "
              f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(plan.cutoff))}")
        print(f"plan       : {plan.describe()}")
        if plan.unsafe:
            print(f"  AVISO: {len(plan.unsafe)} ruta(s) registradas caen fuera del "
                  f"archivo; no se tocan")
        if plan.missing:
            print(f"  {len(plan.missing)} fichero(s) ya no estaban en disco; "
                  f"se cierra su registro")
        if not plan.doomed and not plan.missing:
            return 0

        if args.list:
            for d in plan.doomed[:args.list]:
                cuando = time.strftime('%Y-%m-%d %H:%M', time.localtime(d.row.event_time))
                print(f"  {d.reason:10s} {cuando}  {_human(d.row.size or 0):>9s}  {d.row.rel_path}")
            if len(plan.doomed) > args.list:
                print(f"  ... y {len(plan.doomed)-args.list} más")

        if not args.apply:
            print("\nsimulación: no se ha borrado nada. Añade --apply para ejecutarlo.")
            return 0

        # Bajar la retención puede volver purgables miles de ficheros de golpe,
        # así que se confirma con las cifras delante.
        if not args.yes and sys.stdin.isatty():
            resp = input(f"\n¿Borrar {len(plan.doomed)} fichero(s) y liberar "
                         f"{_human(plan.bytes_freed)}? [escribe SI] ")
            if resp.strip() != "SI":
                print("cancelado")
                return 1

        res = p.execute(plan, dry_run=False)
        print(f"\nborrados   : {res.deleted}")
        print(f"liberado   : {_human(res.bytes_freed)}")
        print(f"directorios vacíos quitados: {res.dirs_removed}")
        for e in res.errors:
            print(f"  ERROR {e}")
        # El criterio de aceptación de la fase 2, comprobado en cada ejecución.
        if res.deleted != len(plan.doomed):
            print(f"  AVISO: se planearon {len(plan.doomed)} y se borraron {res.deleted}")
            return 1
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="frigatevault", description=__doc__)
    p.add_argument("-c", "--config", default=cfgmod.DEFAULT_PATH)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="comprueba conectividad y configuración")
    c.add_argument("--mqtt-wait", type=float, default=10.0)
    c.set_defaults(func=cmd_check)

    w = sub.add_parser("watch", help="escucha MQTT y archiva")
    w.add_argument("--dry-run", action="store_true", help="no escribe nada")
    w.add_argument("--seconds", type=float, default=0, help="parar tras N segundos")
    w.add_argument("--workers", type=int, default=2,
                   help="hilos de archivado en paralelo (cada evento tarda varios segundos)")
    w.add_argument("--queue-size", type=int, default=500,
                   help="tope de la cola; al llenarse se descartan eventos y se avisa")
    w.set_defaults(func=cmd_watch)

    s = sub.add_parser("stats", help="resumen de lo archivado")
    s.set_defaults(func=cmd_stats)

    f = sub.add_parser("forecast", help="cuál de las dos políticas saltará antes")
    f.add_argument("--daily-gib", type=float, default=0,
                   help="ritmo a suponer en GiB/día (por defecto, el observado)")
    f.set_defaults(func=cmd_forecast)

    db = sub.add_parser("dropbox", help="autorización y cola de Dropbox")
    db.add_argument("accion", choices=["status", "auth", "upload", "purge", "retry"])
    db.add_argument("--app-key", default="", help="App key de tu app de Dropbox")
    db.add_argument("--limit", type=int, default=25)
    db.add_argument("--apply", action="store_true", help="ejecutar la purga de verdad")
    db.set_defaults(func=cmd_dropbox)

    pw = sub.add_parser("password", help="pone o quita la contraseña del panel")
    pw.add_argument("password", nargs="?", default="",
                    help="si se omite, se pide sin mostrarla")
    pw.add_argument("--clear", action="store_true", help="dejar el panel abierto")
    pw.set_defaults(func=cmd_password)

    sv = sub.add_parser("serve", help="panel web + archivado en un proceso")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8723)
    sv.add_argument("--workers", type=int, default=3)
    sv.add_argument("--dry-run", action="store_true")
    sv.set_defaults(func=cmd_serve)

    rc = sub.add_parser("reconcile", help="compara el disco con el registro")
    rc.add_argument("--adopt", action="store_true",
                    help="registrar los huérfanos para que la retención pueda con ellos")
    rc.add_argument("--list", type=int, default=10)
    rc.set_defaults(func=cmd_reconcile)

    g = sub.add_parser("purge", help="purga por antigüedad y por tope de espacio")
    g.add_argument("--apply", action="store_true", help="ejecutar (por defecto solo simula)")
    g.add_argument("--yes", action="store_true", help="no pedir confirmación")
    g.add_argument("--days", type=int, default=0, help="retención a usar en su lugar")
    g.add_argument("--max-gib", type=float, default=0, help="tope de espacio en GiB")
    g.add_argument("--list", type=int, default=10, help="cuántos ficheros listar")
    g.set_defaults(func=cmd_purge)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        stream=sys.stdout, format="%(levelname)s %(message)s")
    # httpx escribe una línea por petición: con Dropbox son miles al día.
    for ruidoso in ("smbprotocol", "httpx", "httpcore"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
