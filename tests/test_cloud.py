"""La cola no depende de Dropbox: otro servicio funciona igual y no se mezclan."""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from frigatevault import cloud, db as dbm, health  # noqa: E402
from frigatevault.cloud import (CloudAuthError, CloudClient, CloudError,  # noqa: E402
                                CloudFull, CloudNetworkError, RateLimited)
from frigatevault.cloud_sync import CloudSync  # noqa: E402

DIA = 86400.0


class Nube(CloudClient):
    configured = True
    account_name = "alguien"
    BUSY = "ocupado"

    def __init__(self, kind):
        self.kind = kind
        self.fallo = None
        self.subidos, self.borrados = [], []

    def upload(self, local, remoto):
        if self.fallo:
            raise self.fallo
        self.subidos.append(remoto)

    def delete_start(self, rutas):
        self.borrados += rutas
        return "", ["" for _ in rutas]


class Caso(unittest.TestCase):
    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(cloud.TITLES, {"otra": "Otra nube"}).start()
        self.dir = tempfile.mkdtemp()
        self.ruta = os.path.join(self.dir, "t.db")
        self.store = dbm.Store(self.ruta)
        self.store.BACKOFF_FILE = 0.0
        self.ahora = time.time()
        self.dbx, self.otra = Nube("dropbox"), Nube("otra")

    def tearDown(self):
        self.store.close()

    def archivar(self, n, *, dias=0.5):
        ev, rel = f"e{n}", f"{n}.mp4"
        t = self.ahora - dias * DIA
        self.store.add_event(ev, "Timbre", "person", t, t + 20, selected=True,
                             reason="acepta", source="test")
        with open(os.path.join(self.dir, rel), "wb") as f:
            f.write(b"x")
        self.store.add_file(ev, "video", rel, t, size=1)

    def sync(self, cliente, dias=7):
        return CloudSync(self.store, cliente, archive_dir=self.dir, retention_days=dias)

    def fallidos(self):
        return [f["dest"] for f in self.store.list_failures()]


class TestOtroServicio(Caso):
    def test_cada_fichero_recuerda_donde_esta(self):
        self.archivar(1)
        self.sync(self.dbx).upload_batch()
        self.archivar(2)
        self.sync(self.otra).upload_batch()
        self.assertEqual((len(self.dbx.subidos), len(self.otra.subidos)), (1, 1))
        for c in (self.dbx, self.otra):
            self.assertEqual(self.sync(c).status(fast=True)["files"], 1)
            # Todo vencido: cada uno borra lo suyo y nada más.
            r = self.sync(c, dias=0).purge_step()
            self.assertEqual((r.deleted, c.borrados), (1, c.subidos))

    def test_el_ritmo_aprendido_es_de_cada_uno(self):
        self.store.set_state("dropbox_workers", "3")
        self.assertEqual(self.sync(self.dbx).workers, 3)
        self.assertEqual(self.sync(self.otra).workers, self.sync(self.otra).max_workers)

    def test_errores(self):
        """Solo el rechazo del fichero le gasta un intento; lo demás para la cola."""
        self.archivar(1)
        for error, gasta in ((CloudError("no"), 1), (CloudAuthError("a"), 0),
                             (CloudNetworkError("r"), 0), (CloudFull("f"), 0),
                             (RateLimited(5), 0)):
            with self.subTest(type(error).__name__):
                self.store.conn.execute("UPDATE files SET attempts=0")
                self.otra.fallo = error
                self.sync(self.otra).upload_batch()
                n = self.store.conn.execute("SELECT attempts FROM files").fetchone()[0]
                self.assertEqual(n, gasta)

    def test_lo_que_fallo_en_una_y_llega_a_otra_se_resuelve(self):
        self.archivar(1)
        self.dbx.fallo = CloudError("no")
        s = self.sync(self.dbx)
        for _ in range(dbm.MAX_ATTEMPTS):
            s.upload_batch()
        self.assertEqual(self.fallidos(), ["dropbox"])
        self.assertEqual(self.store.retry_failures(dest="otra"), 1)
        self.sync(self.otra).upload_batch()
        self.assertEqual(self.fallidos(), [])

    def test_un_fallo_en_otra_no_se_apunta_dos_veces_al_reiniciar(self):
        self.archivar(1)
        self.otra.fallo = CloudError("no")
        s = self.sync(self.otra)
        for _ in range(dbm.MAX_ATTEMPTS):
            s.upload_batch()
        self.store.close()
        self.store = dbm.Store(self.ruta)
        self.assertEqual(self.fallidos(), ["otra"])
        self.assertEqual(self.store._protected_names(), {"1.mp4"})

    def test_los_avisos_dicen_su_nombre(self):
        h = health.evaluate({"cloud": {"title": "Otra nube", "needs_authorization": True},
                             "mqtt": {"connected": True}})
        self.assertIn("Otra nube", h.reason)


class TestBaseAnterior(Caso):
    def test_lo_ya_subido_sigue_siendo_de_dropbox(self):
        """Una base de la 1.1 no tiene la columna."""
        self.archivar(1)
        self.sync(self.dbx).upload_batch()
        self.store.close()
        c = sqlite3.connect(self.ruta)
        c.execute("ALTER TABLE files DROP COLUMN cloud")
        c.commit()
        c.close()
        self.store = dbm.Store(self.ruta)
        self.assertEqual(self.store.cloud_totals()["files"], 1)
        self.assertEqual(self.sync(self.dbx, dias=0).purge_step().deleted, 1)


if __name__ == "__main__":
    unittest.main()
