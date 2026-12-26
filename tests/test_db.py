"""Pruebas del estado en SQLite.

Lo que se comprueba aquí no es SQL: es que la base de datos cumple su papel de
autoridad sobre los borrados y de memoria contra el reprocesado.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from frigatevault import db as dbm


class Base(unittest.TestCase):
    ahora = 1789002125.1

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))

    def tearDown(self):
        self.store.close()

    def _evento(self, eid="1789002125.1-abc", cam="Timbre", selected=True):
        self.store.add_event(eid, cam, "person", 1789002125.1, 1789002164.1,
                             selected=selected, reason="acepta", source="mqtt")
        return eid


class TestStore(Base):
    def test_seen_distingue_conocido(self):
        self.assertFalse(self.store.seen("nuevo"))
        eid = self._evento()
        self.assertTrue(self.store.seen(eid))

    def test_alta_repetida_no_duplica(self):
        eid = self._evento()
        self._evento(eid)
        n = self.store.conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        self.assertEqual(n, 1)

    def test_tombstone_impide_recopiar(self):
        """Tras purgar, el evento sigue constando: no debe volver a archivarse."""
        eid = self._evento()
        self.store.add_file(eid, "video", "Timbre/a.mp4", 1789002125.1, size=1000)
        fila = self.store.files_by_age()[0]
        self.store.mark_purged(fila.id)
        self.assertTrue(self.store.seen(eid))
        self.assertEqual(self.store.files_by_age(), [])
        self.assertEqual(self.store.totals()["files"], 0)

    def test_totales(self):
        eid = self._evento()
        self.store.add_file(eid, "video", "a.mp4", 100.0, size=1000)
        self.store.add_file(eid, "snapshot", "a.jpg", 100.0, size=500)
        t = self.store.totals()
        self.assertEqual(t["files"], 2)
        self.assertEqual(t["bytes"], 1500)
        self.assertEqual(t["oldest"], 100.0)

    def test_purga_por_antiguedad_usa_la_hora_del_suceso(self):
        """La retención cuenta desde el evento, no desde la fecha de copia."""
        eid = self._evento()
        self.store.add_file(eid, "video", "viejo.mp4", 1000.0, size=10)
        self.store.add_file(eid, "video", "nuevo.mp4", 9000.0, size=10)
        viejos = self.store.files_older_than(5000.0)
        self.assertEqual([f.rel_path for f in viejos], ["viejo.mp4"])

    def test_orden_por_antiguedad_para_la_cuota(self):
        eid = self._evento()
        for t, n in ((300.0, "c.mp4"), (100.0, "a.mp4"), (200.0, "b.mp4")):
            self.store.add_file(eid, "video", n, t, size=1)
        self.assertEqual([f.rel_path for f in self.store.files_by_age()],
                         ["a.mp4", "b.mp4", "c.mp4"])

    def test_ruta_unica(self):
        """Dos ficheros no pueden reclamar la misma ruta: el purgador borra por ruta."""
        eid = self._evento()
        self.store.add_file(eid, "video", "mismo.mp4", 100.0, size=10)
        self.store.add_file(eid, "video", "mismo.mp4", 100.0, size=20)
        self.assertEqual(self.store.totals()["files"], 1)

    def test_pendientes_y_procesado(self):
        eid = self._evento()
        self.assertEqual(len(self.store.pending_events()), 1)
        self.store.mark_processed(eid)
        self.assertEqual(len(self.store.pending_events()), 0)

    def test_persiste_entre_aperturas(self):
        ruta = os.path.join(self.dir, "p.db")
        with dbm.Store(ruta) as s:
            s.add_event("e1", "Timbre", "person", 1.0, 2.0,
                        selected=True, reason="acepta", source="mqtt")
        with dbm.Store(ruta) as s:
            self.assertTrue(s.seen("e1"))


if __name__ == "__main__":
    unittest.main()


class TestReintentoDeEventos(Base):
    """Un fallo pasajero no puede costar el vídeo para siempre.

    El caso real que lo motivó: el share estuvo unos minutos sin autenticar y
    todos los eventos de esa ventana quedaron marcados como procesados con cero
    ficheros. Sus vídeos se habrían perdido aunque el problema durase dos
    minutos y la grabación siguiera en Frigate quince días.
    """

    def test_un_fallo_deja_el_evento_pendiente(self):
        eid = self._evento()
        self.store.mark_event_failed(eid, "share caído")
        self.assertEqual(len(self.store.pending_events()), 1)
        r = self.store.conn.execute(
            "SELECT attempts, last_error FROM events WHERE event_id=?", (eid,)).fetchone()
        self.assertEqual(r["attempts"], 1)
        self.assertIn("caído", r["last_error"])

    def test_reintentable_hasta_el_tope(self):
        eid = self._evento()
        for _ in range(3):
            self.store.mark_event_failed(eid, "otra vez")
        self.store.conn.execute("UPDATE events SET next_try_at=NULL")   # pasa la espera
        self.assertEqual(len(self.store.retryable_events(max_attempts=5)), 1)
        for _ in range(3):
            self.store.mark_event_failed(eid, "y otra")
        self.assertEqual(self.store.retryable_events(max_attempts=5), [])

    def test_no_reintenta_lo_recien_fallado(self):
        """Si la causa sigue ahí, quemar intentos en el acto no ayuda."""
        eid = self._evento()
        self.store.mark_event_failed(eid, "ahora mismo")
        self.assertEqual(self.store.retryable_events(older_than=120.0), [])

    def test_al_lograrlo_deja_de_reintentarse(self):
        eid = self._evento()
        self.store.mark_event_failed(eid, "fallo")
        self.store.mark_processed(eid)
        self.assertEqual(self.store.retryable_events(), [])
        r = self.store.conn.execute(
            "SELECT last_error FROM events WHERE event_id=?", (eid,)).fetchone()
        self.assertIsNone(r["last_error"])

    def test_cuenta_reintentables_y_abandonados(self):
        a = self._evento("1.0-a")
        self.store.add_event("2.0-b", "Timbre", "person", 2.0, 20.0,
                             selected=True, reason="acepta", source="test")
        self.store.mark_event_failed(a, "x")
        for _ in range(6):
            self.store.mark_event_failed("2.0-b", "y")
        reint, aband = self.store.failed_event_counts()
        self.assertEqual((reint, aband), (1, 1))

    def test_la_migracion_anade_las_columnas(self):
        """Una base de datos ya en marcha no se recrea: se le añade lo que falte."""
        import os
        import sqlite3
        ruta = os.path.join(self.dir, "vieja.db")
        con = sqlite3.connect(ruta)
        con.executescript("""
            CREATE TABLE events (event_id TEXT PRIMARY KEY, camera TEXT, label TEXT,
              start_time REAL, end_time REAL, selected INTEGER, reason TEXT,
              source TEXT, discovered_at REAL, processed_at REAL);
        """)
        con.execute("INSERT INTO events VALUES ('x','Timbre','person',1,2,1,'ok','mqtt',1,NULL)")
        con.commit(); con.close()

        with dbm.Store(ruta) as s:
            self.assertTrue(s.seen("x"))
            s.BACKOFF_EVENT = 0.0
            s.mark_event_failed("x", "prueba")
            self.assertEqual(len(s.retryable_events()), 1)

    def test_resucitar_los_abandonados(self):
        """Lo que los mató suele ser externo y arreglable; cuando se arregla,
        siguen recuperables mientras Frigate conserve la grabación."""
        eid = self._evento()
        for _ in range(6):
            self.store.mark_event_failed(eid, "share caído")
        self.assertEqual(self.store.failed_event_counts(), (0, 1))
        self.assertEqual(self.store.retry_failures(dest="nas"), 1)
        # Vuelve a contar como reintentable, no desaparece: sigue pendiente y
        # ahora el barrido lo recogerá.
        self.assertEqual(self.store.failed_event_counts(), (1, 0))
        self.assertEqual(len(self.store.pending_events()), 1)

    def test_resucitar_no_toca_los_ya_hechos(self):
        hecho = self._evento("1.0-hecho")
        self.store.mark_processed(hecho)
        self.assertEqual(self.store.retry_failures(dest="nas"), 0)

    def test_recoge_lo_que_nunca_se_intento(self):
        """La cola vive en memoria: un reinicio del servicio deja eventos
        registrados que nadie recogería si solo miráramos los que fallaron."""
        eid = self._evento()
        # Descubierto hace rato y sin un solo intento: es lo que queda tras un
        # reinicio a mitad de faena.
        self.store.conn.execute(
            "UPDATE events SET discovered_at=? WHERE event_id=?",
            (self.ahora - 3600, eid))
        pendientes = self.store.retryable_events(older_than=180.0)
        self.assertEqual(len(pendientes), 1)

    def test_no_recoge_los_recien_llegados(self):
        """Uno recién descubierto lo está procesando la cola normal ahora mismo;
        recogerlo aquí lo duplicaría."""
        self._evento()
        self.assertEqual(self.store.retryable_events(older_than=180.0), [])

    def test_los_abandonados_siguen_fuera(self):
        eid = self._evento()
        self.store.conn.execute(
            "UPDATE events SET discovered_at=?, attempts=9 WHERE event_id=?",
            (self.ahora - 3600, eid))
        self.assertEqual(self.store.retryable_events(older_than=180.0), [])

    def test_guarda_los_segundos_que_faltan(self):
        """Que falte un segundo de margen y que falte medio vídeo son cosas muy
        distintas; el recuento de tramos solo no lo distingue."""
        eid = self._evento()
        self.store.add_file(eid, "video", "a.mp4", 100.0, size=10,
                            gaps=1, gap_seconds=2.5)
        r = self.store.conn.execute(
            "SELECT gaps, gap_seconds FROM files WHERE rel_path='a.mp4'").fetchone()
        self.assertEqual(r["gaps"], 1)
        self.assertAlmostEqual(r["gap_seconds"], 2.5)

    def test_la_migracion_soporta_una_base_de_la_version_anterior(self):
        """Regresión: el índice parcial sobre `starred` estaba en el esquema, y
        en una base que venía de antes se creaba sobre una columna que aún no
        existía. Eso abortaba el arranque con la base ya en producción."""
        import os
        import sqlite3
        ruta = os.path.join(self.dir, "v1.db")
        con = sqlite3.connect(ruta)
        con.executescript("""
            CREATE TABLE events (event_id TEXT PRIMARY KEY, camera TEXT, label TEXT,
              start_time REAL, end_time REAL, selected INTEGER, reason TEXT,
              source TEXT, discovered_at REAL, processed_at REAL,
              attempts INTEGER DEFAULT 0, last_error TEXT);
            CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT,
              kind TEXT, rel_path TEXT UNIQUE, size INTEGER, sha256 TEXT,
              event_time REAL, gaps INTEGER DEFAULT 0, nas_state TEXT,
              nas_at REAL, dbx_state TEXT DEFAULT 'pending', dbx_at REAL,
              dbx_path TEXT, attempts INTEGER DEFAULT 0, last_error TEXT);
            INSERT INTO events VALUES ('viejo','Timbre','person',1,2,1,'ok','mqtt',1,2,0,NULL);
            INSERT INTO files VALUES (1,'viejo','video','a.mp4',10,NULL,1,0,'stored',1,
                                      'pending',NULL,NULL,0,NULL);
        """)
        con.commit(); con.close()

        with dbm.Store(ruta) as s:
            self.assertTrue(s.seen("viejo"))
            self.assertTrue(s.set_starred("viejo", True))
            self.assertEqual(s.starred_stats()["events"], 1)
            # Y lo marcado deja de ser purgable, que es el sentido de marcarlo.
            self.assertEqual(s.files_by_age(), [])
