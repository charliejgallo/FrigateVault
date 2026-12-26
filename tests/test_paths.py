"""Pruebas de frigatevault.paths.

Todo aquí es puro: ni red ni disco. El caso que da nombre al fichero es
`test_regresion_utc_dato_real`, construido sobre una medición de la instalación
real; si alguien "arregla" el módulo para usar hora local, ese test cae.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone, timedelta

from frigatevault.paths import (
    Segment,
    archive_path,
    coverage_gaps,
    event_epoch,
    hour_dir,
    hours_spanned,
    parse_snapshot_name,
    segments_in_hour,
    select_segments,
)

UTC = timezone.utc
# La zona del servidor que se midió, para comprobar que NO se usa.
LOCAL = timezone(timedelta(hours=-3))


class TestEventId(unittest.TestCase):
    def test_epoch_de_id_real(self):
        self.assertAlmostEqual(event_epoch("1788983392.10518-a1errs"), 1788983392.10518, places=5)

    def test_id_sin_decimales(self):
        self.assertEqual(event_epoch("1746320494-b9xm0c"), 1746320494.0)

    def test_id_invalido(self):
        for malo in ("", "abc", "-xyz", "1788983392"):
            with self.assertRaises(ValueError):
                event_epoch(malo)

    def test_snapshot_con_y_sin_clean(self):
        self.assertEqual(
            parse_snapshot_name("Exterior02-1788983392.10518-a1errs.jpg"),
            ("Exterior02", "1788983392.10518-a1errs", False, "jpg"),
        )
        self.assertEqual(
            parse_snapshot_name("Timbre-1787671205.378935-d39zmp-clean.webp"),
            ("Timbre", "1787671205.378935-d39zmp", True, "webp"),
        )

    def test_camara_con_guion(self):
        # Nombres como "Hall-Entrada" no deben partir el id.
        got = parse_snapshot_name("Hall-Entrada-1788983392.1-abc.jpg")
        self.assertEqual(got, ("Hall-Entrada", "1788983392.1-abc", False, "jpg"))

    def test_nombre_no_snapshot(self):
        self.assertIsNone(parse_snapshot_name("frigate.db"))


class TestVentanaUTC(unittest.TestCase):
    def test_regresion_utc_dato_real(self):
        """Medido en la instalación real el 2026-09-09.

        `recordings/2026-09-09/00/Timbre/03.41.mp4` tenía mtime 2026-09-08
        21:03:57 en hora local (UTC-3). La ruta va en UTC; con hora local
        apuntaría a `2026-09-08/21/`, tres horas antes, y extraeríamos vídeo
        equivocado sin que saltara ningún error.
        """
        inicio_segmento = datetime(2026, 9, 9, 0, 3, 41, tzinfo=UTC)
        self.assertEqual(hour_dir("Timbre", inicio_segmento), "2026-09-09/00/Timbre")

        # El mismo instante visto en hora local es otro día y otra hora...
        en_local = inicio_segmento.astimezone(LOCAL)
        self.assertEqual(en_local.strftime("%Y-%m-%d/%H"), "2026-09-08/21")
        # ...y aun así hour_dir debe dar el directorio UTC, porque normaliza.
        self.assertEqual(hour_dir("Timbre", en_local), "2026-09-09/00/Timbre")

    def test_exige_timezone(self):
        with self.assertRaises(ValueError):
            hour_dir("Timbre", datetime(2026, 9, 9, 0, 3, 41))

    def test_horas_una_sola(self):
        t = datetime(2026, 9, 9, 14, 10, tzinfo=UTC).timestamp()
        self.assertEqual(len(hours_spanned(t, t + 30)), 1)

    def test_horas_cruzando_hora(self):
        t = datetime(2026, 9, 9, 14, 59, 50, tzinfo=UTC).timestamp()
        horas = hours_spanned(t, t + 30)
        self.assertEqual([h.hour for h in horas], [14, 15])

    def test_horas_cruzando_dia(self):
        t = datetime(2026, 9, 9, 23, 59, 50, tzinfo=UTC).timestamp()
        horas = hours_spanned(t, t + 30)
        self.assertEqual([(h.day, h.hour) for h in horas], [(9, 23), (10, 0)])

    def test_ventana_invertida(self):
        with self.assertRaises(ValueError):
            hours_spanned(100.0, 50.0)


class TestSegmentos(unittest.TestCase):
    """Nombres tomados del directorio real 2026-09-09/00/Timbre."""

    HORA = datetime(2026, 9, 9, 0, 0, tzinfo=UTC)
    REALES = ["03.41.mp4", "03.51.mp4", "04.01.mp4", "04.11.mp4", "04.21.mp4"]

    def test_situa_en_el_tiempo(self):
        segs = segments_in_hour(self.REALES, self.HORA)
        self.assertEqual(len(segs), 5)
        self.assertEqual(segs[0].start, datetime(2026, 9, 9, 0, 3, 41, tzinfo=UTC).timestamp())
        # El final sale del siguiente segmento, no de la duración nominal.
        self.assertEqual(segs[0].end, segs[1].start)
        self.assertAlmostEqual(segs[0].duration, 10.0)

    def test_ultimo_usa_duracion_nominal(self):
        segs = segments_in_hour(self.REALES, self.HORA)
        self.assertAlmostEqual(segs[-1].duration, 10.0)

    def test_ignora_ficheros_ajenos(self):
        segs = segments_in_hour(self.REALES + ["basura.txt", ".DS_Store", "1.mp4"], self.HORA)
        self.assertEqual(len(segs), 5)

    def test_ordena_aunque_llegue_desordenado(self):
        segs = segments_in_hour(list(reversed(self.REALES)), self.HORA)
        self.assertEqual([s.name for s in segs], self.REALES)

    def test_hueco_no_alarga_el_segmento(self):
        # Salto de 5 minutos: el segmento previo dura 10 s, no 5 min.
        segs = segments_in_hour(["03.41.mp4", "08.41.mp4"], self.HORA)
        self.assertAlmostEqual(segs[0].duration, 10.0)

    def test_hueco_de_exactamente_el_doble(self):
        """Regresión: un salto de 20 s se tragaba como un segmento de 20 s.

        El umbral era `<= SEGMENT_SECONDS * 2`, así que este hueco quedaba
        tapado y el archivador daba por cubierto un tramo sin grabación.
        """
        segs = segments_in_hour(["03.41.mp4", "04.01.mp4"], self.HORA)
        self.assertAlmostEqual(segs[0].duration, 10.0)

    def test_segmento_mas_corto_si_lo_corta_un_reinicio(self):
        segs = segments_in_hour(["03.41.mp4", "03.48.mp4"], self.HORA)
        self.assertAlmostEqual(segs[0].duration, 7.0)

    def test_exige_timezone(self):
        with self.assertRaises(ValueError):
            segments_in_hour(self.REALES, datetime(2026, 9, 9, 0, 0))


class TestSeleccion(unittest.TestCase):
    HORA = datetime(2026, 9, 9, 0, 0, tzinfo=UTC)

    def segs(self):
        return segments_in_hour(["03.41.mp4", "03.51.mp4", "04.01.mp4", "04.11.mp4"], self.HORA)

    def base(self):
        return datetime(2026, 9, 9, 0, 3, 41, tzinfo=UTC).timestamp()

    def test_ventana_interior(self):
        b = self.base()
        sel = select_segments(self.segs(), b + 12, b + 15)
        self.assertEqual([s.name for s in sel], ["03.51.mp4"])

    def test_ventana_abarca_varios(self):
        b = self.base()
        sel = select_segments(self.segs(), b + 5, b + 25)
        self.assertEqual([s.name for s in sel], ["03.41.mp4", "03.51.mp4", "04.01.mp4"])

    def test_borde_exacto_no_entra(self):
        b = self.base()
        # [b+10, b+20) es exactamente el segundo segmento: el primero no entra.
        sel = select_segments(self.segs(), b + 10, b + 20)
        self.assertEqual([s.name for s in sel], ["03.51.mp4"])

    def test_ventana_fuera(self):
        b = self.base()
        self.assertEqual(select_segments(self.segs(), b - 500, b - 400), [])


class TestHuecos(unittest.TestCase):
    HORA = datetime(2026, 9, 9, 0, 0, tzinfo=UTC)

    def test_sin_huecos(self):
        segs = segments_in_hour(["03.41.mp4", "03.51.mp4"], self.HORA)
        b = segs[0].start
        self.assertEqual(coverage_gaps(segs, b, b + 20), [])

    def test_hueco_al_principio(self):
        segs = segments_in_hour(["03.41.mp4"], self.HORA)
        b = segs[0].start
        self.assertEqual(coverage_gaps(segs, b - 5, b + 5), [(b - 5, b)])

    def test_hueco_al_final(self):
        segs = segments_in_hour(["03.41.mp4"], self.HORA)
        b = segs[0].start
        self.assertEqual(coverage_gaps(segs, b, b + 15), [(b + 10, b + 15)])

    def test_hueco_intermedio(self):
        segs = segments_in_hour(["03.41.mp4", "04.01.mp4"], self.HORA)
        b = segs[0].start
        self.assertEqual(coverage_gaps(segs, b, b + 30), [(b + 10, b + 20)])

    def test_sin_ninguna_grabacion(self):
        """Frigate purgó los segmentos: la ventana entera es hueco."""
        self.assertEqual(coverage_gaps([], 100.0, 130.0), [(100.0, 130.0)])


class TestRutaDestino(unittest.TestCase):
    def test_ruta_en_hora_local(self):
        # La ruta del archivo la lee un humano, así que va en hora local.
        got = archive_path("Exterior02", "1788983392.10518-a1errs", "person", ".mp4", tz=LOCAL)
        self.assertEqual(got, "Exterior02/2026/09/09/164952-person-1788983392.10518-a1errs.mp4")

    def test_etiqueta_se_sanea(self):
        got = archive_path("Timbre", "1788983392.1-abc", "per son/../x", ".jpg", tz=LOCAL)
        # Los puntos también se sanean: nada de la etiqueta puede escapar del
        # directorio de destino.
        self.assertIn("per_son____x", got)
        self.assertNotIn("..", got.rsplit("/", 1)[-1].replace("1788983392.1", ""))

    def test_sin_etiqueta(self):
        got = archive_path("Timbre", "1788983392.1-abc", "", ".mp4", tz=LOCAL)
        self.assertIn("sin_etiqueta", got)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestDuracionVariable(unittest.TestCase):
    """Medido en la instalación real: las cámaras interiores no dan segmentos de
    10 s, sino que alternan 8 y 12. Suponer 10 recortaba los de 12 e inventaba un
    hueco de 2 s en cada uno."""

    HORA = datetime(2026, 9, 9, 2, 0, tzinfo=UTC)

    def alternos(self) -> list[str]:
        """00.00, 00.12, 00.20, 00.32, 00.40… — el patrón 12/8 real."""
        nombres, t = [], 0
        for i in range(12):
            nombres.append(f"{t // 60:02d}.{t % 60:02d}.mp4")
            t += 12 if i % 2 == 0 else 8
        return nombres

    def test_no_inventa_huecos_con_segmentos_de_12s(self):
        segs = segments_in_hour(self.alternos(), self.HORA)
        huecos = coverage_gaps(segs, segs[0].start, segs[-2].end)
        self.assertEqual(huecos, [], f"huecos inventados: {huecos}")

    def test_respeta_la_duracion_real_de_cada_segmento(self):
        segs = segments_in_hour(self.alternos(), self.HORA)
        self.assertAlmostEqual(segs[0].duration, 12.0)
        self.assertAlmostEqual(segs[1].duration, 8.0)

    def test_sigue_detectando_los_huecos_de_verdad(self):
        """Medir la duración no puede costarnos la detección de huecos."""
        nombres = self.alternos()
        del nombres[5:8]                      # se pierde un tramo real
        segs = segments_in_hour(nombres, self.HORA)
        huecos = coverage_gaps(segs, segs[0].start, segs[-1].end)
        self.assertTrue(huecos, "dejó de ver un hueco real")

    def test_con_pocos_segmentos_cae_al_valor_por_defecto(self):
        segs = segments_in_hour(["00.00.mp4", "00.20.mp4"], self.HORA)
        self.assertAlmostEqual(segs[0].duration, 10.0)

    def test_una_camara_con_segmentos_largos(self):
        """Si una cámara grabase en tramos de 30 s, tampoco hay que recortarla."""
        nombres = [f"{(i*30)//60:02d}.{(i*30)%60:02d}.mp4" for i in range(8)]
        segs = segments_in_hour(nombres, self.HORA)
        self.assertAlmostEqual(segs[0].duration, 30.0)
        self.assertEqual(coverage_gaps(segs, segs[0].start, segs[-2].end), [])
