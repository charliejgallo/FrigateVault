"""Pruebas de los sensores de Home Assistant.

Lo que importa aquí no es el formato de MQTT Discovery sino **cuándo se declara
un problema**: un sensor que se pone en rojo por cualquier contratiempo se
ignora a la semana, y uno que no se pone nunca no sirve de nada.
"""

from __future__ import annotations

import json
import time
import unittest

from frigatevault.ha import BINARY_SENSORS, SENSORS, HaDiscovery, build_state

GIB = 1024 ** 3
MQTT_CAIDO = {"connected": False, "down_since": 1.0}


class Publicador:
    def __init__(self, falla=False):
        self.mensajes = {}
        self.falla = falla

    def __call__(self, topic, payload, retain=False, qos=0):
        if self.falla:
            return False
        self.mensajes[topic] = payload
        return True


def estado(**kw):
    base = {
        "counters": {"errors": 0, "gaps": 0, "median_seconds": 0.4, "dropped": 0},
        "mqtt": {"connected": True},
        "failures": {"total": 0, "unreviewed": 0},
        "totals": {"files": 50, "bytes": 600 * 1024 ** 2},
        "queue": 0, "uptime": 3600,
        "dropbox": {"pending": 0, "files": 50, "stuck": 0},
        "failed_events": {"retryable": 0, "abandoned": 0},
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k].update(v)
        else:
            base[k] = v
    return base


def prevision(**kw):
    base = {"used_bytes": 600 * 1024 ** 2, "quota_bytes": 3 * 1024 ** 4,
            "days": 90.0, "binding": "tiempo", "daily_bytes": 43 * GIB}
    base.update(kw)
    return base


class TestAnuncio(unittest.TestCase):
    def test_publica_todas_las_entidades(self):
        p = Publicador()
        n = HaDiscovery(p).announce()
        self.assertEqual(n, len(SENSORS) + len(BINARY_SENSORS) + 1)       # y la versión
        self.assertTrue(all("/config" in t for t in p.mensajes))

    def test_las_entidades_comparten_dispositivo(self):
        """Para que en HA salgan agrupadas y no sueltas por toda la lista."""
        p = Publicador()
        HaDiscovery(p).announce()
        ids = {json.loads(v)["device"]["identifiers"][0] for v in p.mensajes.values()}
        self.assertEqual(ids, {"frigatevault"})

    def test_todas_leen_del_mismo_topic(self):
        """Un topic por sensor multiplicaría el tráfico sin ganar nada."""
        p = Publicador()
        HaDiscovery(p).announce()
        # La versión va aparte: Home Assistant le pide otro formato.
        topics = {json.loads(v)["state_topic"] for t, v in p.mensajes.items()
                  if "/update/" not in t}
        self.assertEqual(topics, {"frigatevault/state"})

    def test_identificadores_unicos(self):
        p = Publicador()
        HaDiscovery(p).announce()
        uids = [json.loads(v)["unique_id"] for v in p.mensajes.values()]
        self.assertEqual(len(uids), len(set(uids)))

    def test_las_entidades_de_siempre_conservan_su_nombre(self):
        """Hay paneles y automatizaciones que dependen de ellos."""
        p = Publicador()
        HaDiscovery(p).announce()
        ids = {json.loads(v)["object_id"] for v in p.mensajes.values()}
        for k in ("estado", "problema", "mqtt", "ficheros", "espacio_usado",
                  "espacio_pct", "dias_hasta_purga", "manda", "ritmo_diario",
                  "eventos_hoy", "archivados_hoy", "cola", "dropbox_cola",
                  "dropbox_ficheros", "errores", "huecos", "por_evento"):
            self.assertIn(f"frigatevault_{k}", ids)
        self.assertIn("frigatevault_sin_sincronizar", ids)
        self.assertIn("frigatevault_motivo", ids)

    def test_si_no_se_puede_publicar_no_se_da_por_anunciado(self):
        d = HaDiscovery(Publicador(falla=True))
        self.assertEqual(d.announce(), 0)
        self.assertFalse(d.announced)

    def test_retirar_las_entidades(self):
        p = Publicador()
        d = HaDiscovery(p)
        d.announce()
        d.remove()
        self.assertTrue(all(v == "" for v in p.mensajes.values()))


class TestCuandoHayProblema(unittest.TestCase):
    def test_todo_en_orden(self):
        s = build_state(estado(), prevision(), {"eventos": 10, "archivados": 10})
        self.assertEqual(s["estado"], "ok")
        self.assertEqual(s["problema"], "OFF")
        self.assertEqual(s["detalle"], "todo en orden")

    def test_mqtt_caido(self):
        s = build_state(estado(mqtt=MQTT_CAIDO), prevision(), {})
        self.assertEqual(s["problema"], "ON")
        self.assertEqual(s["mqtt"], "OFF")
        self.assertIn("MQTT", s["detalle"])

    def test_cola_descartando(self):
        """Descartar eventos por cola llena es pérdida de datos, no lentitud."""
        s = build_state(estado(counters={"dropped": 5, "last_dropped_at": time.time()}), prevision(), {})
        self.assertEqual(s["problema"], "ON")
        self.assertIn("cola", s["detalle"])

    def test_dropbox_sin_autorizar(self):
        s = build_state(estado(dropbox={"needs_authorization": True}), prevision(), {})
        self.assertEqual(s["problema"], "ON")

    def test_pocos_videos_perdidos_son_una_advertencia(self):
        s = build_state(estado(failures={"total": 3, "unreviewed": 2}), prevision(), {})
        self.assertEqual(s["estado"], "advertencia")
        self.assertEqual(s["problema"], "OFF")
        self.assertIn("2 vídeos sin sincronizar", s["motivo"])
        self.assertEqual(s["sin_sincronizar"], 3)     # el revisado también cuenta

    def test_llenar_el_tope_configurado_no_es_un_problema(self):
        """Con el archivo en régimen se vive entre el 95 y el 100 % del tope."""
        s = build_state(estado(), prevision(used_bytes=int(2.95 * 1024 ** 4)), {})
        self.assertEqual(s["problema"], "OFF")

    def test_el_disco_lleno_si(self):
        s = build_state(estado(nas={"free": 3, "total": 100}), prevision(), {})
        self.assertEqual(s["problema"], "ON")
        self.assertIn("disco", s["motivo"])

    def test_el_motivo_cabe_en_un_sensor(self):
        """Home Assistant descarta un estado de más de 255 caracteres."""
        s = build_state(estado(failures={"total": 1, "unreviewed": 1, "latest": {
            "dest": "nas", "camera": "C" * 400, "event_time": 1}}), prevision(), {})
        self.assertLessEqual(len(s["motivo"]), 255)

    def test_un_error_suelto_no_es_un_problema(self):
        """Si el sensor se pone rojo por cualquier cosa, se ignora a la semana."""
        s = build_state(estado(counters={"errors": 2, "gaps": 4}), prevision(), {})
        self.assertEqual(s["problema"], "OFF")
        self.assertEqual(s["errores"], 2)

    def test_varios_problemas_se_enumeran(self):
        s = build_state(estado(mqtt=MQTT_CAIDO, counters={"dropped": 1, "last_dropped_at": time.time()}),
                        prevision(), {})
        self.assertIn(";", s["detalle"])


class TestValores(unittest.TestCase):
    def test_espacio_en_gib_redondeado(self):
        s = build_state(estado(), prevision(used_bytes=int(1.5 * GIB)), {})
        self.assertEqual(s["espacio_usado"], 1.5)

    def test_porcentaje(self):
        s = build_state(estado(), prevision(used_bytes=GIB, quota_bytes=4 * GIB), {})
        self.assertEqual(s["espacio_pct"], 25.0)

    def test_lo_inalcanzable_no_es_cero(self):
        """`days` viene a None cuando el límite no se alcanza; publicarlo como 0
        haría creer que la purga es inminente."""
        s = build_state(estado(), prevision(days=None), {})
        self.assertEqual(s["dias_hasta_purga"], "unknown")

    def test_contadores_de_hoy(self):
        s = build_state(estado(), prevision(), {"eventos": 37, "archivados": 35})
        self.assertEqual(s["eventos_hoy"], 37)
        self.assertEqual(s["archivados_hoy"], 35)

    def test_el_estado_es_serializable(self):
        s = build_state(estado(), prevision(), {"eventos": 1, "archivados": 1})
        json.dumps(s)   # no debe lanzar


if __name__ == "__main__":
    unittest.main()


class TestEstadoCompleto(unittest.TestCase):
    """Regresión: los totales vivían solo en el endpoint HTTP, así que los
    sensores de HA publicaban cero ficheros mientras Dropbox decía tener
    cincuenta. El estado lo compone el servicio, no cada consumidor."""

    def test_los_ficheros_del_nas_no_pueden_ser_menos_que_los_de_dropbox(self):
        s = build_state(estado(totals={"files": 50}, dropbox={"files": 50}),
                        prevision(), {})
        self.assertEqual(s["ficheros"], 50)
        self.assertGreaterEqual(s["ficheros"], s["dropbox_ficheros"])
