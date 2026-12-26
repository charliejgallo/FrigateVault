"""Pruebas del purgador.

Es el único módulo que borra ficheros, así que lo que más se prueba aquí no es
que borre, sino **que no borre de más**: ficheros que no le constan, rutas que
salen del archivo, y directorios que no están vacíos.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest

from frigatevault import db as dbm
from frigatevault.retention import QUOTA_TARGET, Purger, UnsafePath

DIA = 86400


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.archive = os.path.join(self.dir, "archive")
        os.makedirs(self.archive)
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))
        self.ahora = 1789000000.0
        self.store.add_event("e1", "Timbre", "person", self.ahora, self.ahora + 20,
                             selected=True, reason="acepta", source="test")

    def tearDown(self):
        self.store.close()

    def archivar(self, rel: str, *, edad_dias: float, size: int = 1000) -> str:
        """Crea el fichero en disco y lo registra, como haría el pipeline."""
        full = os.path.join(self.archive, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"x" * size)
        self.store.add_file("e1", "video", rel, self.ahora - edad_dias * DIA, size=size)
        return full

    def purger(self, *, dias: int = 30, tope: int = 10**12) -> Purger:
        return Purger(self.store, self.archive, retention_days=dias, max_bytes=tope)


class TestPlanPorAntiguedad(Base):
    def test_nada_que_purgar(self):
        self.archivar("a.mp4", edad_dias=1)
        plan = self.purger(dias=30).plan(now=self.ahora)
        self.assertEqual(plan.doomed, [])
        self.assertIn("no hay nada", plan.describe())

    def test_purga_lo_viejo_y_solo_lo_viejo(self):
        self.archivar("viejo.mp4", edad_dias=40)
        self.archivar("nuevo.mp4", edad_dias=5)
        plan = self.purger(dias=30).plan(now=self.ahora)
        self.assertEqual([d.row.rel_path for d in plan.doomed], ["viejo.mp4"])
        self.assertEqual(plan.by_reason, {"antigüedad": 1})

    def test_el_borde_exacto_no_se_purga(self):
        self.archivar("justo.mp4", edad_dias=30)
        plan = self.purger(dias=30).plan(now=self.ahora)
        self.assertEqual(plan.doomed, [])


class TestPlanPorCuota(Base):
    def test_purga_hasta_el_objetivo_sin_pasarse(self):
        for i in range(10):
            self.archivar(f"f{i}.mp4", edad_dias=10 - i, size=100)
        tope = 500
        plan = self.purger(dias=999, tope=tope).plan(now=self.ahora)
        restante = plan.total_bytes - plan.bytes_freed
        self.assertLessEqual(restante, tope * QUOTA_TARGET)
        # No debe pasarse: quitar uno menos dejaría por encima del objetivo.
        self.assertGreater(restante + 100, tope * QUOTA_TARGET)

    def test_sacrifica_los_mas_antiguos(self):
        for i in range(5):
            self.archivar(f"f{i}.mp4", edad_dias=10 - i, size=100)
        plan = self.purger(dias=999, tope=200).plan(now=self.ahora)
        # f0 es el más antiguo (10 días), f4 el más nuevo.
        borrados = [d.row.rel_path for d in plan.doomed]
        self.assertEqual(borrados[:3], ["f0.mp4", "f1.mp4", "f2.mp4"])
        self.assertNotIn("f4.mp4", borrados)

    def test_sin_cuota_excedida_no_purga(self):
        self.archivar("a.mp4", edad_dias=1, size=100)
        plan = self.purger(dias=999, tope=10_000).plan(now=self.ahora)
        self.assertEqual(plan.doomed, [])

    def test_ambas_politicas_no_cuentan_dos_veces(self):
        self.archivar("viejo.mp4", edad_dias=40, size=100)
        for i in range(5):
            self.archivar(f"f{i}.mp4", edad_dias=1, size=100)
        plan = self.purger(dias=30, tope=300).plan(now=self.ahora)
        rutas = [d.row.rel_path for d in plan.doomed]
        self.assertEqual(len(rutas), len(set(rutas)), "un fichero condenado dos veces")
        self.assertIn("viejo.mp4", rutas)


class TestSeguridad(Base):
    def test_ruta_que_escapa_del_archivo(self):
        p = self.purger()
        for mala in ("../fuera.mp4", "../../etc/passwd", "a/../../fuera.mp4"):
            with self.assertRaises(UnsafePath):
                p.resolve(mala)

    def test_ruta_absoluta_tambien_se_rechaza(self):
        with self.assertRaises(UnsafePath):
            self.purger().resolve("/etc/passwd")

    def test_ruta_insegura_registrada_no_se_borra(self):
        """Aunque la base de datos diga una barbaridad, no se toca."""
        fuera = os.path.join(self.dir, "fuera.mp4")
        with open(fuera, "wb") as f:
            f.write(b"importante")
        self.store.add_file("e1", "video", "../fuera.mp4", self.ahora - 99 * DIA, size=10)
        plan = self.purger(dias=30).plan(now=self.ahora)
        self.assertEqual(plan.doomed, [])
        self.assertEqual(len(plan.unsafe), 1)
        self.purger(dias=30).execute(plan, dry_run=False)
        self.assertTrue(os.path.exists(fuera), "¡borró un fichero fuera del archivo!")

    def test_no_toca_ficheros_que_no_le_constan(self):
        """Regla 1: lo que no está registrado es invisible para el purgador."""
        huerfano = os.path.join(self.archive, "Timbre", "huerfano.mp4")
        os.makedirs(os.path.dirname(huerfano), exist_ok=True)
        with open(huerfano, "wb") as f:
            f.write(b"no soy suyo")
        self.archivar("Timbre/viejo.mp4", edad_dias=40)

        p = self.purger(dias=30)
        res = p.execute(p.plan(now=self.ahora), dry_run=False)
        self.assertEqual(res.deleted, 1)
        self.assertTrue(os.path.exists(huerfano), "borró un fichero no registrado")


class TestEjecucion(Base):
    def test_dry_run_no_borra_nada(self):
        f = self.archivar("viejo.mp4", edad_dias=40)
        p = self.purger(dias=30)
        plan = p.plan(now=self.ahora)
        res = p.execute(plan, dry_run=True)
        self.assertEqual(res.deleted, 1)
        self.assertTrue(os.path.exists(f), "el dry-run borró")
        self.assertEqual(self.store.totals()["files"], 1)

    def test_execute_hace_exactamente_lo_planeado(self):
        """El criterio de aceptación de la fase 2."""
        self.archivar("viejo1.mp4", edad_dias=40)
        self.archivar("viejo2.mp4", edad_dias=35)
        self.archivar("nuevo.mp4", edad_dias=1)
        p = self.purger(dias=30)
        plan = p.plan(now=self.ahora)
        previstos = {d.row.rel_path for d in plan.doomed}
        bytes_previstos = plan.bytes_freed

        res = p.execute(plan, dry_run=False)
        self.assertEqual(res.deleted, len(previstos))
        self.assertEqual(res.bytes_freed, bytes_previstos)
        self.assertEqual(res.errors, [])
        for rel in previstos:
            self.assertFalse(os.path.exists(os.path.join(self.archive, rel)))
        self.assertTrue(os.path.exists(os.path.join(self.archive, "nuevo.mp4")))

    def test_tombstone_impide_reaparecer(self):
        self.archivar("viejo.mp4", edad_dias=40)
        p = self.purger(dias=30)
        p.execute(p.plan(now=self.ahora), dry_run=False)
        self.assertTrue(self.store.seen("e1"))
        # Un segundo pase no vuelve a proponerlo.
        self.assertEqual(p.plan(now=self.ahora).doomed, [])

    def test_fichero_ya_ausente_cierra_su_registro(self):
        f = self.archivar("fantasma.mp4", edad_dias=40)
        os.remove(f)                      # alguien lo borró por fuera
        p = self.purger(dias=30)
        plan = p.plan(now=self.ahora)
        self.assertEqual(plan.doomed, [])
        self.assertEqual(len(plan.missing), 1)
        p.execute(plan, dry_run=False)
        self.assertEqual(self.store.totals()["files"], 0)

    def test_limpia_directorios_vacios(self):
        self.archivar("Timbre/2026/09/01/a.mp4", edad_dias=40)
        p = self.purger(dias=30)
        p.execute(p.plan(now=self.ahora), dry_run=False)
        self.assertFalse(os.path.exists(os.path.join(self.archive, "Timbre", "2026")))
        self.assertTrue(os.path.isdir(self.archive), "se llevó por delante la raíz")

    def test_no_borra_directorios_con_contenido(self):
        self.archivar("Timbre/2026/09/01/viejo.mp4", edad_dias=40)
        self.archivar("Timbre/2026/09/01/nuevo.mp4", edad_dias=1)
        p = self.purger(dias=30)
        p.execute(p.plan(now=self.ahora), dry_run=False)
        self.assertTrue(os.path.exists(
            os.path.join(self.archive, "Timbre/2026/09/01/nuevo.mp4")))


class TestReconciliacion(Base):
    """La Regla 1 tiene un precio: lo no registrado es intocable, y por tanto
    ocupa espacio que nunca se reclama. Reconciliar es cómo se ve ese precio."""

    def huerfano(self, rel: str, size: int = 50) -> str:
        full = os.path.join(self.archive, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"y" * size)
        return full

    def test_todo_cuadra(self):
        self.archivar("a.mp4", edad_dias=1)
        r = self.purger().reconcile()
        self.assertEqual(r["orphans"], [])
        self.assertEqual(r["ghosts"], [])

    def test_detecta_huerfanos(self):
        self.archivar("a.mp4", edad_dias=1, size=100)
        self.huerfano("Timbre/2026/09/09/222222-person-1789003342.4-ll292l.mp4", size=70)
        r = self.purger().reconcile()
        self.assertEqual(len(r["orphans"]), 1)
        self.assertEqual(r["orphan_bytes"], 70)
        self.assertEqual(r["disk_bytes"], 170)
        self.assertEqual(r["registered_bytes"], 100)

    def test_detecta_fantasmas(self):
        f = self.archivar("a.mp4", edad_dias=1)
        os.remove(f)
        r = self.purger().reconcile()
        self.assertEqual(r["ghosts"], ["a.mp4"])

    def test_ignora_ficheros_a_medias(self):
        """Un `.part` es un ensamblado en curso, no un huérfano."""
        self.huerfano("Timbre/algo.mp4.part")
        self.assertEqual(self.purger().reconcile()["orphans"], [])

    def test_adopcion_usa_la_fecha_del_suceso(self):
        """Si adoptase con la fecha de hoy, no se purgarían nunca a tiempo."""
        rel = "Timbre/2026/09/09/222222-person-1789003342.476271-ll292l.mp4"
        self.huerfano(rel)
        p = self.purger()
        self.assertEqual(p.adopt([rel]), 1)
        fila = [f for f in self.store.files_by_age() if f.rel_path == rel][0]
        self.assertAlmostEqual(fila.event_time, 1789003342.476271, places=3)

    def test_adopcion_sin_fecha_en_el_nombre_cae_al_mtime(self):
        rel = "sueltos/cualquiera.mp4"
        full = self.huerfano(rel)
        os.utime(full, (1789000000, 1789000000))
        self.purger().adopt([rel])
        fila = [f for f in self.store.files_by_age() if f.rel_path == rel][0]
        self.assertAlmostEqual(fila.event_time, 1789000000, places=0)

    def test_adoptado_entra_en_la_retencion(self):
        rel = "Timbre/2026/09/09/222222-person-1789003342.476271-ll292l.mp4"
        self.huerfano(rel)
        p = self.purger(dias=30)
        self.assertEqual(p.plan(now=self.ahora).doomed, [])   # invisible al principio
        p.adopt([rel])
        # 1789003342 es muy posterior a self.ahora-30d, así que con retención
        # corta ya cae.
        p2 = self.purger(dias=0)
        self.assertEqual(len(p2.plan(now=1789003342 + 10 * DIA).doomed), 1)

    def test_adopcion_rechaza_rutas_inseguras(self):
        with self.assertRaises(UnsafePath):
            self.purger().adopt(["../fuera.mp4"])


class TestPrevision(Base):
    def test_manda_el_espacio_cuando_llega_antes(self):
        self.archivar("a.mp4", edad_dias=1, size=1000)
        p = self.purger(dias=3650, tope=2000)
        f = p.forecast(daily_bytes=500, now=self.ahora)
        self.assertEqual(f["binding"], "espacio")
        self.assertAlmostEqual(f["days_until_quota"], 2.0)

    def test_manda_el_tiempo_cuando_llega_antes(self):
        self.archivar("a.mp4", edad_dias=29, size=10)
        p = self.purger(dias=30, tope=10**12)
        f = p.forecast(daily_bytes=1, now=self.ahora)
        self.assertEqual(f["binding"], "tiempo")
        self.assertAlmostEqual(f["days_until_age"], 1.0, places=3)

    def test_sin_ritmo_el_espacio_no_caduca(self):
        self.archivar("a.mp4", edad_dias=1, size=10)
        f = self.purger(dias=30, tope=10**12).forecast(daily_bytes=0, now=self.ahora)
        self.assertEqual(f["days_until_quota"], float("inf"))
        self.assertEqual(f["binding"], "tiempo")


if __name__ == "__main__":
    unittest.main()
