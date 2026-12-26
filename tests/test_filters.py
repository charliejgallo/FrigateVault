"""Pruebas del motor de selección.

Los casos usan las cámaras y proporciones reales de la instalación: tres
exteriores que producen el 98,4 % del volumen y tres interiores que producen el
1,6 %. Por eso el filtro por cámara es el único que reduce de verdad.
"""

from __future__ import annotations

import unittest
from datetime import datetime

from frigatevault.filters import VideoFilter

EXTERIORES = ["Exterior01", "Exterior02", "Timbre"]
INTERIORES = ["Entrada", "HallEntrada", "Terraza"]


class TestVideoFilter(unittest.TestCase):
    def test_sin_reglas_acepta_todo(self):
        f = VideoFilter()
        for cam in EXTERIORES + INTERIORES:
            ok, _ = f.decide(camera=cam, label="person", start=1789002125.0)
            self.assertTrue(ok)

    def test_desactivado_rechaza_todo(self):
        f = VideoFilter(enabled=False)
        ok, motivo = f.decide(camera="Timbre", label="person", start=1789002125.0)
        self.assertFalse(ok)
        self.assertIn("desactivado", motivo)

    def test_excluir_exteriores(self):
        """El corte que baja el volumen de 62 a ~12 GB/día."""
        f = VideoFilter(exclude_cameras=EXTERIORES[:2])
        for cam in EXTERIORES[:2]:
            ok, motivo = f.decide(camera=cam, label="person", start=1789002125.0)
            self.assertFalse(ok)
            self.assertIn(cam, motivo)
        for cam in INTERIORES + ["Timbre"]:
            ok, _ = f.decide(camera=cam, label="person", start=1789002125.0)
            self.assertTrue(ok)

    def test_lista_blanca_de_camaras(self):
        f = VideoFilter(cameras=INTERIORES)
        self.assertTrue(f.decide(camera="Entrada", label="person", start=1.0)[0])
        self.assertFalse(f.decide(camera="Exterior01", label="person", start=1.0)[0])

    def test_exclusion_manda_sobre_inclusion(self):
        f = VideoFilter(cameras=["Timbre"], exclude_cameras=["Timbre"])
        ok, motivo = f.decide(camera="Timbre", label="person", start=1.0)
        self.assertFalse(ok)
        self.assertIn("excluida", motivo)

    def test_etiqueta(self):
        f = VideoFilter(labels=["person"])
        self.assertTrue(f.decide(camera="Timbre", label="person", start=1.0)[0])
        self.assertFalse(f.decide(camera="Timbre", label="dog", start=1.0)[0])

    def test_score_minimo(self):
        f = VideoFilter(min_score=0.75)
        self.assertTrue(f.decide(camera="T", label="person", start=1.0, score=0.80)[0])
        ok, motivo = f.decide(camera="T", label="person", start=1.0, score=0.70)
        self.assertFalse(ok)
        self.assertIn("0.70", motivo)

    def test_duracion_minima_descarta_ruido(self):
        # La media medida es de 25 s; los de 1-2 s suelen ser ruido.
        f = VideoFilter(min_duration=5.0)
        self.assertFalse(f.decide(camera="T", label="person", start=100.0, end=102.0)[0])
        self.assertTrue(f.decide(camera="T", label="person", start=100.0, end=130.0)[0])

    def test_duracion_maxima(self):
        f = VideoFilter(max_duration=60.0)
        self.assertFalse(f.decide(camera="T", label="person", start=100.0, end=400.0)[0])

    def test_sin_end_no_aplica_duracion(self):
        """Un evento aún abierto no puede descartarse por su duración."""
        f = VideoFilter(min_duration=30.0)
        self.assertTrue(f.decide(camera="T", label="person", start=100.0, end=None)[0])

    def test_franja_horaria(self):
        medianoche = datetime(2026, 9, 9, 0, 30).timestamp()
        mediodia = datetime(2026, 9, 9, 12, 30).timestamp()
        f = VideoFilter(hours=list(range(22, 24)) + list(range(0, 7)))
        self.assertTrue(f.decide(camera="T", label="person", start=medianoche)[0])
        self.assertFalse(f.decide(camera="T", label="person", start=mediodia)[0])

    def test_siempre_da_un_motivo(self):
        """El panel muestra el motivo; sin él no hay forma de saber por qué falta un vídeo."""
        for f in (VideoFilter(), VideoFilter(enabled=False), VideoFilter(labels=["car"]),
                  VideoFilter(min_score=0.9), VideoFilter(exclude_cameras=["T"])):
            _, motivo = f.decide(camera="T", label="person", start=1.0, end=20.0)
            self.assertTrue(motivo.strip(), f"{f} no dio motivo")


if __name__ == "__main__":
    unittest.main()


class TestReposo(unittest.TestCase):
    """El reposo antes de ensamblar.

    Frigate escribe los segmentos de 10 s al cerrarlos, así que un evento recién
    terminado todavía no tiene grabación para su padding posterior. Sin esperar,
    TODOS los vídeos salen con un hueco al final.
    """

    def pipeline(self, **kw):
        from frigatevault.pipeline import Pipeline, Settings
        s = Settings(**kw)
        return Pipeline(smb=None, store=None, vfilter=VideoFilter(), settings=s)

    def evento(self, start=1000.0, end=1020.0):
        from frigatevault.mqtt import Event
        return Event("1000.0-abc", "Timbre", "person", start, end, 0.8, True, True)

    def test_espera_hasta_que_la_grabacion_deberia_existir(self):
        p = self.pipeline(post_padding=5.0, settle_delay=30.0)
        # fin del evento + padding + reposo
        self.assertEqual(p.ready_at(self.evento()), 1020.0 + 5.0 + 30.0)

    def test_el_reposo_cuenta_desde_el_fin_de_la_ventana(self):
        """Más padding posterior exige esperar más, no lo mismo."""
        corto = self.pipeline(post_padding=0.0, settle_delay=30.0)
        largo = self.pipeline(post_padding=20.0, settle_delay=30.0)
        self.assertEqual(largo.ready_at(self.evento()) - corto.ready_at(self.evento()), 20.0)

    def test_sin_end_time_usa_el_inicio(self):
        p = self.pipeline(post_padding=5.0, settle_delay=30.0)
        ev = self.evento()
        ev = type(ev)(ev.event_id, ev.camera, ev.label, 1000.0, None, 0.8, True, True)
        self.assertEqual(p.ready_at(ev), 1000.0 + 5.0 + 30.0)

    def test_reposo_cero_no_espera(self):
        p = self.pipeline(post_padding=0.0, settle_delay=0.0)
        self.assertEqual(p.ready_at(self.evento()), 1020.0)
