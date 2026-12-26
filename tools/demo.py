"""The real panel on made-up data: no Frigate, no NAS, no Dropbox.

    .venv/bin/python tools/demo.py            # http://127.0.0.1:8799
    .venv/bin/python tools/demo.py --lang pt

Used to try changes to the panel and to take the README screenshots. Every
camera, event and picture is invented; the scenes are the drawings in
tools/demo/. Needs ffmpeg and rsvg-convert (`brew install librsvg` or
`apt install librsvg2-bin`). Everything goes to a temporary folder.
"""

import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from frigatevault import api, config, service  # noqa: E402
from frigatevault.cloud import CloudClient  # noqa: E402
from frigatevault.dropbox import Tokens  # noqa: E402
from frigatevault.mqtt import Event  # noqa: E402

ART = os.path.join(ROOT, "tools", "demo")
DAY, GIB = 86400.0, 1024 ** 3
SECONDS = 8

# scene: name, share of the events, and who shows up:
# (drawing, label, height in px, y of the feet, x from, x to)
CAMERAS = {
    "front_door": ("Front door", 5, [("courier", "person", 330, 600, 560, 690),
                                     ("person", "person", 260, 480, 520, 640),
                                     ("kitten", "cat", 95, 560, 330, 720)]),
    "driveway": ("Driveway", 6, [("car", "car", 125, 280, 1100, 300),
                                 ("person", "person", 290, 640, 820, 700),
                                 ("dog", "dog", 130, 610, 980, 640)]),
    "backyard": ("Backyard", 4, [("dog", "dog", 150, 600, 1000, 640),
                                 ("kitten", "cat", 100, 440, 860, 380),
                                 ("person", "person", 300, 620, 760, 860)]),
    "garage": ("Garage", 2, [("person", "person", 330, 660, 960, 800)]),
    "side_gate": ("Side gate", 2, [("person", "person", 310, 640, 560, 660),
                                   ("kitten", "cat", 90, 590, 760, 520)]),
    "patio": ("Patio", 3, [("kitten", "cat", 105, 660, 900, 560),
                           ("person", "person", 320, 650, 470, 600)]),
}


def run(*cmd):
    subprocess.run(cmd, check=True)


def draw(tmp):
    """One clip and one snapshot per scene, subject and light."""
    for f in os.listdir(ART):
        run("rsvg-convert", os.path.join(ART, f), "-o", os.path.join(tmp, f[:-4] + ".png"))

    def clip(job):
        scene, (who, _, h, feet, x0, x1), night = job
        out = os.path.join(tmp, f"{scene}-{who}-{night}")
        # At night cameras switch to infrared: grey, grainy, darker at the edges.
        look = ("hue=s=0,eq=contrast=1.15:brightness=-0.05,noise=alls=14:allf=t,vignette=PI/4.5"
                if night else "noise=alls=5:allf=t,vignette=PI/6")
        run("ffmpeg", "-loglevel", "error", "-y", "-loop", "1", "-t", str(SECONDS),
            "-r", "12", "-i", f"{tmp}/{scene}.png", "-i", f"{tmp}/{who}.png",
            "-filter_complex",
            f"[1]scale=-2:{h}{',hflip' if x1 > x0 and who in ('kitten', 'dog', 'car') else ''}[s];"
            f"[0][s]overlay=x='{x0}+({x1}-{x0})*t/{SECONDS}'"
            f":y='{feet}-h-abs(sin(t*7))*{h * .012:.1f}',{look},format=yuv420p",
            "-c:v", "libx264", "-crf", "27", "-movflags", "+faststart", out + ".mp4")
        run("ffmpeg", "-loglevel", "error", "-y", "-ss", str(SECONDS * .55), "-i", out + ".mp4",
            "-frames:v", "1", "-q:v", "3", out + ".jpg")

    jobs = [(s, w, n) for s, (_, _, who) in CAMERAS.items() for w in who for n in (0, 1)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(clip, jobs))


def fill(svc, tmp, archive, days):
    """`days` of history. Only the last hours have files behind them."""
    rnd = random.Random(11)
    now = time.time()
    c = svc.store.conn
    c.execute("BEGIN")
    n = 0
    for d in range(days):
        for _ in range(int(rnd.gauss(230, 25))):
            hour = min(23.99, max(0, rnd.choice((rnd.gauss(9, 2.5), rnd.gauss(18.5, 3),
                                                 rnd.uniform(0, 24)))))
            midnight = now - now % DAY + time.timezone - d * DAY
            t = midnight + hour * 3600
            if t > now - 90:
                continue
            scene = rnd.choices(list(CAMERAS), [v[1] for v in CAMERAS.values()])[0]
            camera, _, who = CAMERAS[scene]
            who = rnd.choices(who, [3 if w[1] != "cat" else 1 for w in who])[0]
            night = int(not 6.5 < time.localtime(t).tm_hour + .5 < 20.5)
            n += 1
            ev = SimpleNamespace(id=f"{t:.6f}-demo{n}", length=max(4, rnd.lognormvariate(2.7, .6)))
            ok, reason = svc.pipeline.filter.decide(
                camera=camera, label=who[1], start=t, end=t + ev.length,
                score=rnd.uniform(.62, .97))
            svc.store.add_event(ev.id, camera, who[1], t, t + ev.length,
                                selected=ok, reason=reason, source="mqtt")
            c.execute("UPDATE events SET processed_at=? WHERE event_id=?", (t + 60, ev.id))
            day = time.strftime("%Y-%m-%d", time.localtime(t))
            for kind, ext in (("video", "mp4"), ("snapshot", "jpg")):
                if kind == "video" and not ok:
                    continue
                rel = f"{day}/{scene}/{ev.id}.{ext}"
                if now - t < 1.5 * DAY:
                    os.makedirs(os.path.dirname(os.path.join(archive, rel)), exist_ok=True)
                    os.link(os.path.join(tmp, f"{scene}-{who[0]}-{night}.{ext}"),
                            os.path.join(archive, rel))
                gap = rnd.uniform(1, 6) if kind == "video" and rnd.random() < .03 else 0
                size = int((ev.length + 10) * rnd.uniform(.7, 1.1) * 1024 ** 2
                           if kind == "video" else rnd.uniform(300, 700) * 1024)
                svc.store.add_file(ev.id, kind, rel, t, size=size, gaps=int(gap > 0),
                                   gap_seconds=gap)
                recent = now - t < 7 * DAY
                c.execute("UPDATE files SET nas_at=?, dbx_state=?, dbx_at=? WHERE rel_path=?",
                          (t + 60, "stored" if recent else "purged", t + 120, rel))
    c.execute("COMMIT")

    lost = c.execute("SELECT event_id FROM events WHERE selected AND start_time < ?"
                     " ORDER BY start_time DESC LIMIT 1 OFFSET 40", (now - DAY,)).fetchone()[0]
    c.execute("DELETE FROM files WHERE event_id=? AND kind='video'", (lost,))
    svc.store.mark_event_failed(
        lost, service.tr("los {0} segmento(s) que guarda Frigate están vacíos o dañados", 3),
        final=True)


class Dropbox(CloudClient):
    kind = "dropbox"
    configured = True
    tokens = Tokens(app_key="demo", refresh_token="demo", account="demo@example.com")
    account_name = tokens.account

    def space_usage(self, **_):
        return {"used": int(412 * GIB), "allocated": int(2048 * GIB)}

    def close(self):
        pass


class Share:
    """Just enough of a Frigate share for the file browser."""

    def scandir(self, path, **_):
        names = {"": ["frigate"], "frigate": ["clips", "exports", "recordings"]}.get(path, [])
        return [SimpleNamespace(name=n, is_dir=True, size=0) for n in names]


def build(tmp, lang, days):
    archive = os.path.join(tmp, "archive")
    os.makedirs(archive)
    path = os.path.join(tmp, "config.json")
    with open(path, "w") as f:
        json.dump({"language": lang,
                   "smb": {"host": "192.0.2.10", "share": "media", "username": "demo",
                           "password": "demo"},
                   "nas": {"archive_dir": archive},
                   "filter": {"exclude_cameras": ["Garage"], "min_duration": 5},
                   "retention": {"nas_days": 60, "dropbox_days": 7, "max_bytes_nas": 512 * GIB},
                   "dropbox": {"tokens_path": os.path.join(tmp, "tokens.json")},
                   "db_path": os.path.join(tmp, "demo.db")}, f)
    svc = service.Service(config.load(path))
    svc.dropbox = svc.cloud.client = Dropbox()
    svc.smb = svc.pipeline.smb = Share()
    fill(svc, tmp, archive, days)

    now = time.time()
    svc.started_at = now - 12.4 * DAY
    online = threading.Event()
    online.set()

    class Listener(SimpleNamespace):
        last_message = property(lambda self: time.time() - 1 - 3 * abs(math.sin(time.time())))

    svc.listener = Listener(connected=online, messages=48210, events=2787, down_since=None,
                            rejected="", frigate_offline_since=None)
    svc.counters = service.Counters(processed=2787, archived_bytes=int(48.6 * GIB), skipped=391,
                                    gaps=61, gap_seconds=203, last_event_at=now - 40,
                                    durations=[1.4, 1.9, 2.6])
    svc.last_upload = {"at": now - 75, "uploaded": 12, "bytes": 190 * 1024 ** 2,
                       "skipped": 0, "failed": 0}
    service.disk = lambda _: {"free": int(5.9 * 1024 * GIB), "total": 8 * 1024 * GIB}
    api.shutil = SimpleNamespace(disk_usage=lambda _: SimpleNamespace(
        free=int(5.9 * 1024 * GIB), used=int(2.1 * 1024 * GIB), total=8 * 1024 * GIB))
    api._state.update(service=svc, config_path=path)

    # A few events that happened while the NAS was "off", for the recovery card.
    off = now - 1.6 * DAY
    svc.recovery.heartbeat(now=off)
    svc.recovery.heartbeat(now=off + 5.2 * 3600)
    rnd = random.Random(7)
    missing = [Event(f"{off + 400 * i:.6f}-off{i}", rnd.choice(["Driveway", "Front door", "Patio"]),
                     "person", off + 400 * i, off + 400 * i + rnd.randint(8, 40), 0.8, True, True)
               for i in range(46)]

    def events(since, until):
        with svc.store._lock:
            known = [Event(r["event_id"], r["camera"], r["label"], r["start_time"], r["end_time"],
                           0.8, True, True) for r in svc.store.conn.execute(
                "SELECT * FROM events WHERE start_time >= ? AND start_time < ?", (since, until))]
        return known + [e for e in missing if since <= e.start_time < until]

    svc.recovery.frigate.events = events


if __name__ == "__main__":
    import uvicorn

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--lang", default="en")
    p.add_argument("--port", type=int, default=8799)
    p.add_argument("--days", type=int, default=45)
    a = p.parse_args()
    tmp = tempfile.mkdtemp(prefix="frigatevault-demo-")
    try:
        draw(tmp)
        build(tmp, a.lang, a.days)
        print(f"http://127.0.0.1:{a.port}", flush=True)
        uvicorn.run(api.app, host="127.0.0.1", port=a.port, lifespan="off", log_level="warning")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
