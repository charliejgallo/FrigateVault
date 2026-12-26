"""Snapshots según la versión de Frigate.

Frigate 0.18 dejó de guardar el `.jpg` anotado: en `clips/` solo queda
`<camara>-<id>-clean.webp`. Buscar solo el jpg no da error —que falte un
snapshot es normal— así que el día de la actualización todos los eventos
empezaron a archivarse sin imagen y nada lo avisó.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from frigatevault import db as dbm
from frigatevault.filters import VideoFilter
from frigatevault.mqtt import Event
from frigatevault.pipeline import Outcome, Pipeline, Settings
from frigatevault.smb import SmbError, SmbNotFound

EID = "1789399922.493728-8sgl31"
JPG = f"Timbre-{EID}.jpg"
WEBP = f"Timbre-{EID}-clean.webp"


class SmbFalso:
    def __init__(self, *nombres, averia=False):
        self.hay = set(nombres)
        self.averia = averia
        self.pedidos: list[str] = []

    def download(self, remoto, destino):
        nombre = remoto.rsplit("/", 1)[1]
        self.pedidos.append(nombre)
        if self.averia:
            raise SmbError("red caída")
        if nombre not in self.hay:
            raise SmbNotFound(remoto)
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        with open(destino, "wb") as f:
            f.write(b"imagen de " + nombre.encode())
        return os.path.getsize(destino)


class TestSnapshots(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.archive = os.path.join(self.dir, "archive")
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))

    def tearDown(self):
        self.store.close()

    def copiar(self, smb, **kw):
        p = Pipeline(smb, self.store, VideoFilter(),
                     Settings(archive_dir=self.archive, **kw))
        ev = Event(EID, "Timbre", "person", 1789399922.49, 1789399940.0, 0.9, True, True)
        self.store.add_event(EID, "Timbre", "person", ev.start_time, ev.end_time,
                             selected=True, reason="acepta", source="test")
        p._copy_snapshots(ev, Outcome(EID, "Timbre"))
        with self.store._lock:
            filas = self.store.conn.execute(
                "SELECT kind, rel_path FROM files ORDER BY id").fetchall()
        for r in filas:
            self.assertTrue(os.path.exists(os.path.join(self.archive, r["rel_path"])))
        return [(r["kind"], "webp" if r["rel_path"].endswith(".webp") else "jpg")
                for r in filas]

    def test_frigate_017_guarda_el_jpg(self):
        self.assertEqual(self.copiar(SmbFalso(JPG, WEBP)), [("snapshot", "jpg")])

    def test_frigate_017_con_copia_limpia(self):
        self.assertEqual(self.copiar(SmbFalso(JPG, WEBP), keep_clean_copies=True),
                         [("snapshot", "jpg"), ("clean", "webp")])

    def test_frigate_018_el_webp_es_el_snapshot(self):
        """El caso que se rompió: sin jpg, el evento se quedaba sin imagen."""
        self.assertEqual(self.copiar(SmbFalso(WEBP)), [("snapshot", "webp")])

    def test_frigate_018_no_duplica_con_copia_limpia(self):
        self.assertEqual(self.copiar(SmbFalso(WEBP), keep_clean_copies=True),
                         [("snapshot", "webp")])

    def test_sin_ninguna_imagen_no_es_un_fallo(self):
        self.assertEqual(self.copiar(SmbFalso()), [])

    def test_una_averia_no_rompe_el_evento(self):
        self.assertEqual(self.copiar(SmbFalso(JPG, averia=True)), [])
