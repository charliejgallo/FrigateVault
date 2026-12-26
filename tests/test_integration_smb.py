"""Pruebas de integración contra el servidor real.

Se saltan solas si no hay `config.local.json`, así que la suite sigue corriendo
en una máquina sin acceso al share.

La prueba que importa es `test_mtime_confirma_la_ventana_utc`. Comparar imágenes
no sirve para esto: se probó, y con una cámara fija el fondo de las 19:00 y el de
las 22:00 dan distancias de 14,7 frente a 16,9 — ruido, no señal. El mtime del
fichero en el servidor sí es una fuente de verdad **independiente del nombre del
directorio**: si la ruta que calculamos en UTC y el reloj del sistema de ficheros
coinciden, la interpretación es correcta.
"""

from __future__ import annotations

import json
import os
import unittest

from frigatevault.assembler import assemble, plan_event
from frigatevault.smb import SmbClient, SmbConfig

CONFIG = os.path.join(os.path.dirname(__file__), "..", "config.local.json")

# Frigate cierra el segmento algo después de su instante nominal de fin: en la
# instalación medida, unos 6 s. 60 s de margen distingue de sobra el caso bueno
# de un desfase de zona horaria, que sería de horas.
TOLERANCIA_CIERRE = 60.0


def _cfg():
    if not os.path.exists(CONFIG):
        raise unittest.SkipTest("sin config.local.json: no hay servidor contra el que probar")
    with open(CONFIG) as f:
        return json.load(f)


class TestSmbReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = _cfg()["smb"]
        cls.smb = SmbClient(SmbConfig(cls.cfg["host"], cls.cfg["share"],
                                      cls.cfg["username"], cls.cfg["password"]))
        cls.smb.connect()
        cls.root = cls.cfg["frigate_root"]

    @classmethod
    def tearDownClass(cls):
        cls.smb.close()

    def _ultima_hora_con_grabacion(self):
        dias = sorted(self.smb.listdir(f"{self.root}/recordings"))
        for dia in reversed(dias):
            for hora in sorted(self.smb.listdir(f"{self.root}/recordings/{dia}"), reverse=True):
                cams = self.smb.listdir(f"{self.root}/recordings/{dia}/{hora}", missing_ok=True)
                for cam in cams:
                    segs = self.smb.scandir(f"{self.root}/recordings/{dia}/{hora}/{cam}",
                                            missing_ok=True)
                    if len(segs) >= 3:
                        return dia, hora, cam, segs
        self.skipTest("no se encontró ninguna hora con grabación suficiente")

    def test_listado_de_recordings(self):
        dias = self.smb.listdir(f"{self.root}/recordings")
        self.assertTrue(dias, "recordings/ vacío")
        self.assertRegex(sorted(dias)[-1], r"^\d{4}-\d{2}-\d{2}$")

    def test_directorio_inexistente_no_reintenta(self):
        import time
        t0 = time.time()
        self.assertEqual(self.smb.listdir(f"{self.root}/recordings/1999-01-01/00/Nadie",
                                          missing_ok=True), [])
        # Con reintentos y backoff esto tardaría segundos; "no existe" es una
        # respuesta, no un fallo de red.
        self.assertLess(time.time() - t0, 1.0)

    def test_mtime_confirma_la_ventana_utc(self):
        """El reloj del sistema de ficheros y la ruta calculada deben concordar.

        Recorre el camino real —`plan_event` → `hour_dir` → ruta remota— y luego
        pregunta al servidor por el mtime de los ficheros que ha localizado. Es
        importante que pase por `plan_event` y no reconstruya la hora por su
        cuenta: si `hour_dir` apuntara al directorio de otra hora, los nombres
        `MM.SS` de allí serían igual de plausibles y la selección parecería
        correcta. Solo el mtime del fichero elegido delata el desfase.
        """
        dia, hora, cam, segs = self._ultima_hora_con_grabacion()
        from datetime import datetime, timezone
        from frigatevault.paths import segments_in_hour

        inicio_hora = datetime.strptime(f"{dia} {hora}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        situados = segments_in_hour([s.name for s in segs], inicio_hora)
        start, end = situados[0].start + 1, situados[min(2, len(situados) - 1)].end - 1

        plan = plan_event(self.smb, cam, start, end, frigate_root=self.root)
        self.assertTrue(plan.located, "plan_event no localizó ningún segmento")

        for loc in plan.located:
            mtime = self.smb.stat(loc.remote).mtime
            desvio = mtime - loc.segment.end
            self.assertLessEqual(
                abs(desvio), TOLERANCIA_CIERRE,
                f"{loc.remote}: su mtime está a {desvio/3600:+.2f}h del instante que "
                f"le atribuye la ruta. Señal de que la ventana se está calculando en "
                f"hora local en vez de UTC.")

    def test_plan_cubre_una_ventana_reciente(self):
        dia, hora, cam, segs = self._ultima_hora_con_grabacion()
        from datetime import datetime, timezone
        from frigatevault.paths import segments_in_hour
        inicio_hora = datetime.strptime(f"{dia} {hora}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        situados = segments_in_hour([s.name for s in segs], inicio_hora)

        # Ventana dentro del tramo grabado, para exigir cobertura completa.
        start = situados[0].start + 1
        end = min(situados[2].end - 1, start + 20)
        plan = plan_event(self.smb, cam, start, end, frigate_root=self.root)
        self.assertTrue(plan.located, f"no se localizó nada para {cam} en {dia}/{hora}")
        self.assertEqual(plan.gaps, [], f"huecos inesperados: {plan.describe()}")

    def test_ensamblado_produce_video_valido(self):
        import tempfile
        dia, hora, cam, segs = self._ultima_hora_con_grabacion()
        from datetime import datetime, timezone
        from frigatevault.paths import segments_in_hour
        inicio_hora = datetime.strptime(f"{dia} {hora}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        situados = segments_in_hour([s.name for s in segs], inicio_hora)
        start, end = situados[0].start + 1, situados[1].end - 1

        with tempfile.TemporaryDirectory() as tmp:
            plan = plan_event(self.smb, cam, start, end, frigate_root=self.root)
            out = os.path.join(tmp, "sub", "evento.mp4")
            res = assemble(self.smb, plan, out)
            self.assertTrue(os.path.exists(out))
            self.assertGreater(res.size, 100_000)
            # Segmentos completos: el vídeo cubre al menos la ventana pedida.
            self.assertGreaterEqual(res.duration, end - start - 1)
            self.assertFalse(os.path.exists(out + ".part"), "quedó un .part sin renombrar")


if __name__ == "__main__":
    unittest.main(verbosity=2)
