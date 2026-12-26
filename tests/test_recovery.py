"""Recuperar lo ocurrido con el NAS apagado, y no escribir en un disco ajeno.

La base de Frigate es una de verdad, con su esquema y en modo WAL; lo único de
mentira es la red, que es una carpeta.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from unittest import mock

from fastapi.testclient import TestClient

from frigatevault import api
from frigatevault.disk_mark import NOMBRE
from frigatevault.frigate_db import FrigateDb, FrigateDbError
from frigatevault.mqtt import Event
from frigatevault.recovery import StalePlan
from frigatevault.smb import Entry, SmbNotFound, SmbUnavailable

from tests import test_failures

ESQUEMA = """CREATE TABLE "event" ("id" VARCHAR(30) NOT NULL PRIMARY KEY,
 "label" VARCHAR(20) NOT NULL, "camera" VARCHAR(20) NOT NULL, "start_time" DATETIME NOT NULL,
 "end_time" DATETIME, "top_score" REAL, "false_positive" INTEGER, "zones" JSON NOT NULL,
 "thumbnail" TEXT, "has_clip" INTEGER NOT NULL, "has_snapshot" INTEGER NOT NULL,
 "data" JSON NOT NULL);
CREATE INDEX "event_start_time_end_time" ON "event" ("start_time" DESC, "end_time" DESC);"""


class OtroShare:
    def __init__(self, raiz):
        self.raiz = raiz

    def _r(self, p):
        r = os.path.join(self.raiz, p)
        if not os.path.exists(r):
            raise SmbNotFound(p)
        return r

    def listdir(self, p=""):
        if not os.path.isdir(self.raiz):
            raise SmbUnavailable("BAD_NETWORK_NAME")
        return os.listdir(self._r(p))

    def stat(self, p):
        st = os.stat(self._r(p))
        return Entry(os.path.basename(p), st.st_size, st.st_mtime, False)

    @contextmanager
    def open(self, p):
        with open(self._r(p), "rb") as f:
            yield f


class Base(test_failures.Caso):
    def setUp(self):
        super().setUp()
        self.frigate = self.base("app_configs/ccab4aaf_frigate-fa")

    def servicio(self, **kw):
        svc = super().servicio(**kw)
        svc.recovery.frigate._abrir = lambda s: OtroShare(os.path.join(self.dir, s))
        return svc

    def base(self, carpeta):
        d = os.path.join(self.dir, carpeta)
        os.makedirs(d)
        ruta = os.path.join(d, "frigate.db")
        con = sqlite3.connect(ruta, isolation_level=None)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(ESQUEMA)
        con.close()
        return ruta

    def en_frigate(self, *evs, **kw):
        con = sqlite3.connect(self.frigate, isolation_level=None)
        for e in evs:
            f = dict(end=e.end_time, fp=None, clip=1, data='{"top_score": 0.83}') | kw
            con.execute("INSERT INTO event VALUES (?,?,?,?,?,NULL,?,'[]',NULL,?,0,?)",
                        (e.event_id, e.label, e.camera, e.start_time, f["end"], f["fp"],
                         f["clip"], f["data"]))
        con.close()             # la última conexión vuelca el WAL

    def barrer(self):
        """Lo que hacen el barrido y los trabajadores, sin hilos."""
        for r in self.svc.store.retryable_events(limit=100, older_than=180.0):
            self.svc.pipeline.process(
                Event(r["event_id"], r["camera"], r["label"], r["start_time"],
                      r["end_time"], 1.0 if r["selected"] else 0.0, True, r["has_clip"] != 0),
                retry=True)


class TestRecuperar(Base):
    def test_trae_solo_lo_que_falta(self):
        a, b, c = self.grabar(), self.grabar(), self.grabar("Exterior01")
        self.en_frigate(a, b, c)
        self.svc.pipeline.process(a)
        p = self.svc.scan_missing(days=1)
        self.assertEqual((p["found"], p["missing"], p["with_video"]), (3, 2, 2))
        self.assertGreater(p["bytes"], 0)
        self.assertEqual({x["camera"] for x in p["by_camera"]}, {"Timbre", "Exterior01"})
        self.assertFalse(self.svc.store.seen(b.event_id), "mirar no cambia nada")

        self.assertEqual(self.svc.recover(p["id"]), 2)
        self.assertEqual(self.svc.recovery.status()["pending"], 2)
        self.barrer()
        self.assertEqual(self.svc.recovery.status()["pending"], 0)
        self.assertEqual(self.svc.store.totals()["files"], 3)
        self.assertEqual(self.svc.scan_missing(days=1)["missing"], 0)

    def test_lo_que_no_debe_volver(self):
        """Ni lo purgado, ni lo que está en curso, ni lo que aún llega por MQTT."""
        purgado, abierto, falso, cola = (self.grabar() for _ in range(4))
        self.svc.pipeline.process(purgado)
        for f in self.svc.store.files_by_age():
            self.svc.store.mark_purged(f.id)
        self.en_frigate(purgado, cola)
        self.en_frigate(abierto, end=None)
        self.en_frigate(falso, fp=1)
        now = time.time()
        self.en_frigate(Event("reciente", "Timbre", "person", now - 60, now - 30, 1, 0, True))
        self.en_frigate(Event("viejo", "Timbre", "person", now - 99 * 86400,
                              now - 99 * 86400 + 9, 1, 0, True))
        self.svc._inflight.add(cola.event_id)
        self.assertEqual(self.svc.scan_missing()["missing"], 0)

    def test_respeta_el_filtro_y_su_score(self):
        self.svc.pipeline.filter.min_score = 0.5
        bueno, malo = self.grabar(), self.grabar()
        self.en_frigate(bueno)
        self.en_frigate(malo, data='{"top_score": 0.2}')
        p = self.svc.scan_missing(days=1)
        self.assertEqual((p["missing"], p["with_video"]), (2, 1))
        self.svc.recover(p["id"])
        self.barrer()
        self.assertEqual([f.event_id for f in self.svc.store.files_by_age()], [bueno.event_id])

    def test_sin_grabacion_no_es_un_fallo(self):
        """Frigate ya borró el vídeo: queda registrado, sin alarma."""
        e = Event("sinvideo", "Timbre", "person", self.t0, self.t0 + 9, 1, False, True)
        self.en_frigate(e)
        self.svc.recover(self.svc.scan_missing(days=1)["id"])
        self.barrer()
        self.assertEqual(self.svc.store.failure_stats()["total"], 0)
        self.assertEqual(self.svc.recovery.status()["pending"], 0)

    def test_lo_nuevo_va_antes(self):
        viejo, nuevo = self.grabar(), self.grabar()
        self.en_frigate(viejo)
        self.svc.recover(self.svc.scan_missing(days=1)["id"])
        self.svc.pipeline.register(nuevo)
        self.assertEqual([r["event_id"] for r in self.svc.store.retryable_events()],
                         [nuevo.event_id, viejo.event_id])

    def test_solo_se_recupera_lo_que_se_enseno(self):
        self.en_frigate(self.grabar())
        p = self.svc.scan_missing(days=1)
        self.svc.scan_missing(days=1)
        with self.assertRaises(StalePlan):
            self.svc.recover(p["id"] - 1)

    def test_sobrevive_a_un_reinicio(self):
        self.en_frigate(self.grabar())
        self.svc.recover(self.svc.scan_missing(days=1)["id"])
        self.reiniciar()
        self.assertEqual(self.svc.recovery.status()["pending"], 1)
        self.barrer()
        self.assertEqual(self.svc.store.totals()["files"], 1)

    def test_la_parada_se_apunta_y_se_olvida_al_recuperar(self):
        r, t = self.svc.recovery, time.time()
        r.heartbeat(now=t - 9000)
        r.heartbeat(now=t - 8970)
        self.assertIsNone(r.gap(), "medio minuto es lo normal")
        r.heartbeat(now=t - 1000)
        r.heartbeat(now=t)
        self.assertEqual((r.gap()["from"], r.gap()["to"]), (t - 8970, t), "se amplía")
        self.en_frigate(self.grabar())
        self.svc.recover(self.svc.scan_missing(since_gap=True)["id"])
        self.assertIsNone(r.gap())


class TestBaseDeFrigate(Base):
    def test_elige_la_que_esta_en_uso(self):
        otra = self.base("app_configs/ccab4aaf_frigate-fa-beta")
        os.utime(otra, (1, 1))
        self.assertEqual(self.svc.recovery.frigate.find(),
                         ("app_configs", "ccab4aaf_frigate-fa/frigate.db"))

    def test_nombre_antiguo_del_share_y_ruta_a_mano(self):
        shutil.move(os.path.join(self.dir, "app_configs"),
                    os.path.join(self.dir, "addon_configs"))
        self.assertEqual(self.svc.recovery.frigate.find()[0], "addon_configs")
        f = FrigateDb(lambda s: None, path="otro/mi/frigate.db")
        self.assertEqual(f.find(), ("otro", "mi/frigate.db"))

    def test_si_no_esta_se_dice_como_arreglarlo(self):
        shutil.rmtree(os.path.join(self.dir, "app_configs"))
        with self.assertRaisesRegex(FrigateDbError, "Samba"):
            self.svc.scan_missing()

    def test_se_lee_aunque_sea_grande_y_no_se_toca(self):
        """Muchas páginas, para que haya que ir a buscarlas a bloques distintos."""
        con = sqlite3.connect(self.frigate)
        t = time.time() - 5 * 86400
        con.executemany("INSERT INTO event VALUES (?,'person','Timbre',?,?,NULL,NULL,'[]',?,1,1,'{}')",
                        [(f"e{i}", t + i, t + i + 5, "x" * 900) for i in range(20000)])
        con.commit()
        con.close()
        antes = (os.path.getmtime(self.frigate), sorted(os.listdir(os.path.dirname(self.frigate))))
        evs = self.svc.recovery.frigate.events(t + 100, t + 15100)
        self.assertEqual((len(evs), evs[0].event_id, evs[-1].event_id), (15000, "e100", "e15099"))
        self.assertEqual(antes, (os.path.getmtime(self.frigate),
                                 sorted(os.listdir(os.path.dirname(self.frigate)))))

    def test_si_cambia_mientras_se_lee_se_repite(self):
        import apsw
        f = self.svc.recovery.frigate
        with mock.patch.object(f, "_leer", side_effect=[apsw.CorruptError("x"), []]) as m:
            self.assertEqual(f.events(0, 1), [])
            self.assertEqual(m.call_count, 2)
        with mock.patch.object(f, "_leer", side_effect=apsw.CorruptError("x")):
            with self.assertRaises(FrigateDbError):
                f.events(0, 1)

    def test_basura_no_tumba_nada(self):
        with open(self.frigate, "wb") as f:
            f.write(b"esto no es sqlite" * 1000)
        with self.assertRaises(FrigateDbError):
            self.svc.scan_missing()


class TestDisco(Base):
    def desmontar(self):
        """Docker crea la carpeta que falta: existe, está vacía y se puede escribir."""
        os.rename(self.archivo, self.archivo + "-montado")
        os.makedirs(self.archivo)

    def montar(self):
        shutil.rmtree(self.archivo)
        os.rename(self.archivo + "-montado", self.archivo)

    def test_sin_montar_no_se_escribe_ni_se_pierde(self):
        a, b = self.grabar(), self.grabar()
        self.svc.pipeline.process(a)
        self.assertTrue(os.path.exists(os.path.join(self.archivo, NOMBRE)))
        self.desmontar()
        self.reiniciar()
        out = self.svc.pipeline.process(b)
        self.assertTrue(out.deferred, "queda en espera, sin gastar intentos")
        self.assertEqual(os.listdir(self.archivo), [])
        self.assertTrue(self.svc.status()["nas"]["wrong_disk"])

        self.svc.nas_probe.down_since = time.time() - 600
        self.assertEqual(self.svc.health().state, "problema")

        self.montar()
        self.svc.store.conn.execute("UPDATE events SET next_try_at=0, discovered_at=0")
        self.barrer()
        self.assertEqual(self.svc.store.totals()["files"], 2)
        self.svc.nas_probe.run()
        self.assertFalse(self.svc.status()["nas"]["wrong_disk"])

    def test_sin_montar_no_se_purga_ni_se_descarta_la_cola_de_dropbox(self):
        self.svc.pipeline.process(self.grabar())
        self.desmontar()
        with self.assertRaises(OSError):
            self.svc.run_purge(dry_run=False)
        r = self.svc.cloud.upload_batch()
        self.assertEqual((r.uploaded, r.skipped), (0, 0))
        self.assertEqual(self.svc.store.count_pending_upload()[0], 1)

    def test_al_actualizar_con_el_disco_sin_montar_no_se_marca_el_que_no_es(self):
        """La primera vez que corre esta versión todavía no hay marca."""
        self.svc.pipeline.process(self.grabar())
        os.unlink(os.path.join(self.archivo, NOMBRE))
        self.svc.store.set_state("disk_mark", "")
        self.desmontar()
        self.assertFalse(self.svc.disk.ok())
        self.assertEqual(os.listdir(self.archivo), [])
        self.montar()
        self.assertTrue(self.svc.disk.ok())

    def test_base_nueva_sobre_un_archivo_que_ya_estaba(self):
        self.svc.pipeline.process(self.grabar())
        self.svc.store.close()
        os.unlink(os.path.join(self.dir, "fv.db"))
        self.svc = self.servicio()
        self.assertTrue(self.svc.disk.ok())

    def test_cambio_de_disco_a_proposito(self):
        self.svc.pipeline.process(self.grabar())
        self.desmontar()
        api._state["service"] = self.svc
        c = TestClient(api.app)
        self.assertFalse(self.svc.disk.ok())
        self.assertTrue(c.post("/api/disk/accept").json()["ok"])
        self.assertTrue(self.svc.disk.ok())

    def test_la_marca_no_es_un_huerfano(self):
        self.svc.pipeline.process(self.grabar())
        self.assertEqual(self.svc.purger().reconcile()["orphans"], [])


class TestApi(Base):
    def test_de_punta_a_punta(self):
        self.en_frigate(self.grabar())
        api._state["service"] = self.svc
        c = TestClient(api.app)
        p = c.post("/api/recover/scan", json={"days": 1}).json()
        self.assertEqual(p["missing"], 1)
        self.assertEqual(c.post("/api/recover", json={"id": 1}).status_code, 409)
        p = c.post("/api/recover/scan", json={"days": 1}).json()
        self.assertEqual(c.post("/api/recover", json={"id": p["id"]}).json(), {"queued": 1})
        self.assertEqual(c.get("/api/status").json()["recovery"]["pending"], 1)
        shutil.rmtree(os.path.join(self.dir, "app_configs"))
        self.assertEqual(c.post("/api/recover/scan", json={}).status_code, 502)
