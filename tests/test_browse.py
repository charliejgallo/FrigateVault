"""Pruebas de la consulta del archivo.

Lo que se prueba con más cuidado es la paginación: con cientos de miles de filas,
un cursor mal hecho no da error — simplemente se salta eventos o los repite, y
eso no se nota hasta que echas de menos algo concreto.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from frigatevault import db as dbm
from frigatevault.browse import (Filters, counts, decode_cursor, encode_cursor,
                                 query)

BASE = 1789000000.0


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))
        self.n = 0

    def tearDown(self):
        self.store.close()

    def evento(self, *, cam="Timbre", label="person", offset=0.0, dur=20.0,
               video=True, gaps=0, starred=False):
        self.n += 1
        eid = f"{BASE + offset:.6f}-e{self.n}"
        self.store.add_event(eid, cam, label, BASE + offset, BASE + offset + dur,
                             selected=video, reason="acepta", source="test")
        self.store.add_file(eid, "snapshot", f"{eid}.jpg", BASE + offset, size=600)
        if video:
            self.store.add_file(eid, "video", f"{eid}.mp4", BASE + offset,
                                size=12_000_000, gaps=gaps, gap_seconds=gaps * 1.7)
        if starred:
            self.store.set_starred(eid, True)
        return eid


class TestPaginacion(Base):
    def test_recorre_todo_sin_repetir_ni_saltarse_nada(self):
        """La prueba que importa: un cursor mal hecho no falla, solo pierde
        eventos, y eso no se nota hasta que echas de menos uno concreto."""
        esperados = {self.evento(offset=i * 10) for i in range(50)}
        vistos, cursor = [], ""
        for _ in range(20):
            p = query(self.store, Filters(), limit=7, cursor=cursor)
            vistos += [i["event_id"] for i in p["items"]]
            cursor = p["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(vistos), len(set(vistos)), "repitió eventos")
        self.assertEqual(set(vistos), esperados, "se saltó eventos")

    def test_eventos_en_el_mismo_instante(self):
        """Seis cámaras mirando lo mismo empiezan a la vez; sin desempate por id
        uno se repetiría o se perdería en el corte de página."""
        for cam in ("Exterior01", "Exterior02", "Timbre", "Entrada", "Terraza"):
            self.evento(cam=cam, offset=0.0)
        vistos, cursor = [], ""
        while True:
            p = query(self.store, Filters(), limit=2, cursor=cursor)
            vistos += [i["event_id"] for i in p["items"]]
            cursor = p["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(vistos), 5)
        self.assertEqual(len(set(vistos)), 5)

    def test_por_defecto_los_mas_nuevos_primero(self):
        self.evento(offset=0)
        ultimo = self.evento(offset=1000)
        p = query(self.store, Filters(), limit=10)
        self.assertEqual(p["items"][0]["event_id"], ultimo)

    def test_orden_ascendente(self):
        primero = self.evento(offset=0)
        self.evento(offset=1000)
        p = query(self.store, Filters(), limit=10, order="asc")
        self.assertEqual(p["items"][0]["event_id"], primero)

    def test_sabe_si_hay_mas_sin_contar_el_total(self):
        for i in range(5):
            self.evento(offset=i * 10)
        p = query(self.store, Filters(), limit=2)
        self.assertTrue(p["has_more"])
        self.assertTrue(p["next_cursor"])

    def test_la_ultima_pagina_no_ofrece_cursor(self):
        self.evento()
        p = query(self.store, Filters(), limit=10)
        self.assertFalse(p["has_more"])
        self.assertEqual(p["next_cursor"], "")

    def test_un_cursor_manipulado_no_rompe(self):
        self.evento()
        for malo in ("%%%", "aaaa", "e30", ""):
            query(self.store, Filters(), limit=5, cursor=malo)

    def test_el_cursor_va_y_vuelve(self):
        c = encode_cursor(1789012345.5, "id-con-guiones")
        self.assertEqual(decode_cursor(c), (1789012345.5, "id-con-guiones"))


class TestFiltros(Base):
    def claves(self, f):
        return {i["event_id"] for i in query(self.store, f, limit=100)["items"]}

    def test_por_camara(self):
        a = self.evento(cam="Timbre")
        self.evento(cam="Exterior01")
        self.assertEqual(self.claves(Filters(cameras=["Timbre"])), {a})

    def test_por_varias_camaras(self):
        a = self.evento(cam="Timbre")
        b = self.evento(cam="Entrada")
        self.evento(cam="Exterior01")
        self.assertEqual(self.claves(Filters(cameras=["Timbre", "Entrada"])), {a, b})

    def test_por_etiqueta(self):
        a = self.evento(label="dog")
        self.evento(label="person")
        self.assertEqual(self.claves(Filters(labels=["dog"])), {a})

    def test_por_rango_de_fechas(self):
        self.evento(offset=0)
        b = self.evento(offset=5000)
        self.assertEqual(self.claves(Filters(since=BASE + 1000)), {b})

    def test_por_duracion(self):
        corto = self.evento(dur=1.0)
        largo = self.evento(dur=120.0)
        self.assertEqual(self.claves(Filters(min_duration=30)), {largo})
        self.assertEqual(self.claves(Filters(max_duration=10)), {corto})

    def test_con_y_sin_video(self):
        con = self.evento(video=True)
        sin = self.evento(video=False)
        self.assertEqual(self.claves(Filters(with_video=True)), {con})
        self.assertEqual(self.claves(Filters(with_video=False)), {sin})

    def test_con_huecos(self):
        roto = self.evento(gaps=2)
        self.evento(gaps=0)
        self.assertEqual(self.claves(Filters(with_gaps=True)), {roto})

    def test_marcados(self):
        m = self.evento(starred=True)
        self.evento()
        self.assertEqual(self.claves(Filters(starred=True)), {m})

    def test_los_filtros_se_combinan(self):
        bueno = self.evento(cam="Timbre", label="dog", dur=60)
        self.evento(cam="Timbre", label="person", dur=60)
        self.evento(cam="Entrada", label="dog", dur=60)
        self.evento(cam="Timbre", label="dog", dur=2)
        self.assertEqual(
            self.claves(Filters(cameras=["Timbre"], labels=["dog"], min_duration=30)),
            {bueno})

    def test_sin_filtros_sale_todo(self):
        ids = {self.evento(offset=i) for i in range(5)}
        self.assertEqual(self.claves(Filters()), ids)


class TestDatosDeCadaFila(Base):
    def test_trae_los_ficheros_para_el_reproductor(self):
        self.evento(gaps=1)
        item = query(self.store, Filters(), limit=1)["items"][0]
        self.assertIsNotNone(item["video_id"])
        self.assertIsNotNone(item["snapshot_id"])
        self.assertEqual(item["gaps"], 1)
        self.assertAlmostEqual(item["gap_seconds"], 1.7)

    def test_un_evento_sin_video_lo_dice(self):
        """Casi la mitad no tienen vídeo; la lista debe distinguirlos o parece
        que falta material."""
        self.evento(video=False)
        item = query(self.store, Filters(), limit=1)["items"][0]
        self.assertIsNone(item["video_id"])
        self.assertIsNotNone(item["snapshot_id"])
        self.assertFalse(item["selected"])

    def test_duracion_calculada(self):
        self.evento(dur=42.5)
        self.assertAlmostEqual(query(self.store, Filters(), limit=1)["items"][0]["duration"],
                               42.5)


class TestRecuento(Base):
    def test_cuenta_y_suma(self):
        for i in range(3):
            self.evento(offset=i * 10)
        c = counts(self.store, Filters())
        self.assertEqual(c["events"], 3)
        self.assertGreater(c["bytes"], 0)

    def test_respeta_los_filtros(self):
        self.evento(cam="Timbre")
        self.evento(cam="Exterior01")
        self.assertEqual(counts(self.store, Filters(cameras=["Timbre"]))["events"], 1)


if __name__ == "__main__":
    unittest.main()


class TestPlanDeConsulta(Base):
    """Regresión del día en que la lista tardó 90 s.

    Sin índice en files(event_id), cada evento recorría todos los ficheros; en
    pruebas con cincuenta filas no se nota nada, así que se mira el plan que
    elige SQLite en lugar de cronometrar.
    """

    def plan(self, sql, args):
        with self.store._lock:
            return [r[3] for r in self.store.conn.execute("EXPLAIN QUERY PLAN " + sql, args)]

    def assert_usa_indice(self, pasos):
        texto = "\n".join(pasos)
        self.assertNotRegex(texto, r"SCAN f\b", f"recorre files entero:\n{texto}")
        self.assertIn("idx_files_event", texto, texto)

    def test_la_lista_une_ficheros_por_indice(self):
        from frigatevault.browse import _page_sql
        for i in range(30):
            self.evento(offset=i * 10, gaps=i % 2)
        for f in (Filters(), Filters(cameras=["Timbre"]), Filters(with_gaps=True),
                  Filters(starred=True), Filters(hours=[22, 23, 0])):
            where, args = f.where()
            sql, args = _page_sql(where, args, "DESC", 31)
            self.assert_usa_indice(self.plan(sql, args))

    def test_la_pagina_se_elige_antes_de_unir(self):
        """El LIMIT va dentro: agrupar todo el archivo para mostrar 30 no escala."""
        from frigatevault.browse import _page_sql
        sql, _ = _page_sql("1=1", [], "DESC", 31)
        interior = sql[sql.index("FROM (SELECT"):sql.index(") e")]
        self.assertIn("LIMIT ?", interior)
        self.assertNotIn("files", interior)

    def test_el_indice_llega_a_una_base_ya_creada(self):
        with self.store._lock:
            self.store.conn.execute("DROP INDEX idx_files_event")
        self.store.close()
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))
        with self.store._lock:
            nombres = {r[1] for r in self.store.conn.execute("PRAGMA index_list(files)")}
        self.assertIn("idx_files_event", nombres)

    def test_la_pagina_sigue_trayendo_sus_ficheros(self):
        eid = self.evento(gaps=2)
        it = query(self.store, Filters())["items"][0]
        self.assertEqual(it["event_id"], eid)
        self.assertIsNotNone(it["video_id"])
        self.assertIsNotNone(it["snapshot_id"])
        self.assertEqual(it["bytes"], 12_000_600)
        self.assertEqual(it["gaps"], 2)
