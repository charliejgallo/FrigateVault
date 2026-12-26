"""Pruebas del simulador.

Lo que se comprueba es que la estimación responda a lo que se le cambia: si
apretar un filtro no baja el coste, el simulador no sirve para decidir nada.
"""

from __future__ import annotations

import os
import tempfile
import unittest

from frigatevault import db as dbm
from frigatevault.filters import VideoFilter
from frigatevault.simulator import FALLBACK_VIDEO_BPS, Simulator

DIA = 86400.0


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))
        self.ahora = 1789000000.0
        self.sim = Simulator(self.store, pre_padding=5.0, post_padding=5.0)

    def tearDown(self):
        self.store.close()

    def evento(self, eid, cam, *, hace_dias=1.0, dur=20.0, label="person"):
        t = self.ahora - hace_dias * DIA
        self.store.add_event(eid, cam, label, t, t + dur,
                             selected=True, reason="acepta", source="test")
        return eid

    def archivo(self, eid, size, kind="video", rel=None):
        self.store.add_file(eid, kind, rel or f"{eid}.{kind}", self.ahora, size=size)


class TestCalibracion(Base):
    def test_sin_datos_usa_los_valores_de_referencia(self):
        tabla, medido = self.sim.video_bps()
        self.assertFalse(medido)
        self.assertEqual(tabla, {})

    def test_mide_bitrate_por_camara(self):
        """Cámaras distintas tienen bitrates distintos; una media global los mezcla."""
        self.evento("a", "Exterior01", dur=20.0)
        self.archivo("a", 30 * 1024 * 1024)
        self.evento("b", "Timbre", dur=20.0)
        self.archivo("b", 10 * 1024 * 1024)
        tabla, medido = self.sim.video_bps()
        self.assertTrue(medido)
        self.assertGreater(tabla["Exterior01"], tabla["Timbre"] * 2)


class TestEstimacion(Base):
    def poblar(self, n_ext=10, n_int=2):
        for i in range(n_ext):
            self.evento(f"e{i}", "Exterior01", hace_dias=1 + i * 0.05)
        for i in range(n_int):
            self.evento(f"i{i}", "Entrada", hace_dias=1 + i * 0.05)

    def test_sin_eventos_no_estima_nada(self):
        e = self.sim.estimate(VideoFilter(), now=self.ahora)
        self.assertEqual(e.events_per_day, 0)
        self.assertEqual(e.total_bytes_per_day, 0)

    def test_cuenta_por_camara(self):
        self.poblar()
        e = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        self.assertEqual(e.by_camera["Exterior01"]["events"], 10)
        self.assertEqual(e.by_camera["Entrada"]["events"], 2)

    def test_apretar_el_filtro_baja_el_coste(self):
        """Si esto no se cumple, el simulador no vale para decidir."""
        self.poblar()
        todo = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        sin_ext = self.sim.estimate(VideoFilter(exclude_cameras=["Exterior01"]),
                                    window_days=7, now=self.ahora)
        self.assertLess(sin_ext.video_bytes_per_day, todo.video_bytes_per_day)
        self.assertLess(sin_ext.selected_per_day, todo.selected_per_day)

    def test_los_snapshots_no_dependen_del_filtro_de_video(self):
        """Se archivan siempre: son el índice visual completo."""
        self.poblar()
        a = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        b = self.sim.estimate(VideoFilter(enabled=False), window_days=7, now=self.ahora)
        self.assertAlmostEqual(a.snapshot_bytes_per_day, b.snapshot_bytes_per_day)
        self.assertEqual(b.video_bytes_per_day, 0.0)

    def test_sin_snapshots_no_suma_snapshots(self):
        self.poblar()
        e = self.sim.estimate(VideoFilter(), window_days=7,
                              keep_snapshots=False, now=self.ahora)
        self.assertEqual(e.snapshot_bytes_per_day, 0.0)

    def test_el_clean_copy_suma(self):
        self.poblar()
        sin = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        con = self.sim.estimate(VideoFilter(), window_days=7, keep_clean=True, now=self.ahora)
        self.assertGreater(con.snapshot_bytes_per_day, sin.snapshot_bytes_per_day)

    def test_redondea_a_segmentos_completos(self):
        """Se archivan segmentos enteros: un evento de 1 s no cuesta 1 s."""
        self.evento("x", "Timbre", dur=1.0, hace_dias=1.0)
        self.evento("y", "Timbre", dur=1.0, hace_dias=1.1)
        e = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        # 1 s + 10 de padding -> 11 -> se redondea a 20 s de segmentos.
        esperado_por_evento = 20.0 * FALLBACK_VIDEO_BPS
        total_periodo = e.video_bytes_per_day * e.days_observed
        self.assertAlmostEqual(total_periodo, 2 * esperado_por_evento, delta=1.0)

    def test_dias_hasta_el_tope(self):
        self.poblar()
        e = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        tope = int(e.total_bytes_per_day * 10)
        self.assertAlmostEqual(e.days_until(tope), 10.0, places=3)

    def test_sin_coste_el_tope_no_se_alcanza(self):
        e = self.sim.estimate(VideoFilter(), now=self.ahora)
        self.assertEqual(e.days_until(1000), float("inf"))

    def test_informa_del_tamano_de_la_muestra(self):
        """Extrapolar un día desde veinte minutos es ruidoso: hay que poder avisarlo."""
        self.poblar(n_ext=3, n_int=0)
        e = self.sim.estimate(VideoFilter(), window_days=7, now=self.ahora)
        self.assertEqual(e.sample_events, 3)
        self.assertGreater(e.days_observed, 0)


if __name__ == "__main__":
    unittest.main()


class TestCalibracionRealista(Base):
    """Regresión: el padding se sumaba una vez por cámara en vez de una por
    evento, así que el divisor quedaba minúsculo y el bitrate salía inflado.
    Con datos reales el simulador predecía 111 GiB/día donde la ocupación
    medida eran 67."""

    def test_el_bitrate_no_se_infla_con_muchos_eventos(self):
        # 50 eventos de 20 s. Con padding 5+5 y segmentos de 10 s, cada vídeo
        # ocupa 30 s exactos: 50 x 30 = 1500 s de vídeo archivado.
        BYTES = 3_000_000          # por evento
        for i in range(50):
            self.evento(f"e{i}", "Timbre", hace_dias=1 + i * 0.01, dur=20.0)
            self.archivo(f"e{i}", BYTES)
        tabla, medido = self.sim.video_bps()
        self.assertTrue(medido)
        esperado = (50 * BYTES) / 1500.0
        self.assertAlmostEqual(tabla["Timbre"], esperado, delta=esperado * 0.02)

    def test_la_estimacion_reproduce_lo_ya_archivado(self):
        """Estimar el coste de lo que YA se archivó tiene que dar lo que ocupa;
        si no, el simulador no sirve para decidir nada."""
        BYTES = 3_000_000
        for i in range(40):
            self.evento(f"e{i}", "Timbre", hace_dias=1 + i * 0.02, dur=20.0)
            self.archivo(f"e{i}", BYTES)
        est = self.sim.estimate(VideoFilter(), window_days=7,
                                keep_snapshots=False, now=self.ahora)
        estimado_periodo = est.video_bytes_per_day * est.days_observed
        self.assertAlmostEqual(estimado_periodo, 40 * BYTES,
                               delta=40 * BYTES * 0.05)
