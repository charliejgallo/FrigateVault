"""Pruebas del motor de avisos.

Lo que se comprueba es el criterio, no el formato: avisar de todo hace que se
ignoren los avisos, y avisar solo de lo ruidoso deja fuera el fallo que más daño
hace —que el servicio parezca sano y no esté archivando nada—.
"""

from __future__ import annotations

import unittest

from frigatevault.alerts import AlertEngine

HORA = 3600.0
AHORA = 1789000000.0
CAIDO = {"connected": False, "events": 100, "down_since": AHORA - HORA}
DESCARTA = {"dropped": 4, "last_dropped_at": AHORA - 60}


def estado(**kw):
    base = {
        "counters": {"dropped": 0, "errors": 0, "last_event_at": AHORA - 60},
        "mqtt": {"connected": True, "events": 100},
        "dropbox": {}, "failures": {}, "uptime": 10 * HORA,
        "last_archived_at": AHORA - 60,
    }
    for k, v in kw.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k].update(v)
        else:
            base[k] = v
    return base


def prevision(**kw):
    base = {"used_bytes": 10, "quota_bytes": 1000, "days": 90.0, "binding": "tiempo"}
    base.update(kw)
    return base


class TestCriterio(unittest.TestCase):
    def claves(self, st=None, fc=None, **kw):
        e = AlertEngine()
        return {a.key for a in e.evaluate(st or estado(), fc or prevision(),
                                          now=kw.get("now", AHORA))}

    def test_todo_bien_no_avisa(self):
        self.assertEqual(self.claves(), set())

    def test_mqtt_caido(self):
        self.assertIn("mqtt", self.claves(estado(mqtt=CAIDO)))

    def test_descartes_son_perdida_de_datos(self):
        self.assertIn("cola_llena", self.claves(estado(counters=DESCARTA)))

    def test_errores_sueltos_no_avisan(self):
        """Un error puntual ya se ve en el panel; avisar de cada uno quema el aviso."""
        self.assertEqual(self.claves(estado(counters={"errors": 3})), set())

    def test_espacio_al_limite(self):
        """Del disco de verdad. Llegar al tope configurado es lo normal."""
        self.assertIn("espacio", self.claves(estado(nas={"free": 4, "total": 100})))
        self.assertEqual(self.claves(fc=prevision(used_bytes=990, quota_bytes=1000)), set())

    def test_purgar_a_diario_no_es_noticia(self):
        """Este aviso se repitió 291 veces siendo el funcionamiento normal."""
        self.assertEqual(self.claves(fc=prevision(days=0, purging=True)), set())

    def test_purga_inminente(self):
        self.assertIn("purga_cerca", self.claves(fc=prevision(days=3)))

    def test_purga_lejana_no_avisa(self):
        self.assertNotIn("purga_cerca", self.claves(fc=prevision(days=60)))

    def test_dropbox_sin_autorizar(self):
        self.assertIn("dropbox_auth", self.claves(estado(dropbox={"needs_authorization": True})))

    def test_videos_fallidos(self):
        self.assertIn("videos_fallidos", self.claves(estado(failures={"unreviewed": 2})))


class TestSilencioSospechoso(unittest.TestCase):
    """El aviso que más importa: parecer sano sin archivar nada.

    Durante la puesta en marcha pasó dos veces —el share sin autenticar y las
    credenciales SMB fallando— y en ambos casos el panel se veía perfecto porque
    a esas horas no llegaban eventos.
    """

    def claves(self, st, now=AHORA):
        return {a.key for a in AlertEngine().evaluate(st, prevision(), now=now)}

    def test_avisa_si_lleva_horas_sin_archivar(self):
        st = estado(last_archived_at=AHORA - 5 * HORA)
        self.assertIn("sin_archivar", self.claves(st))

    def test_no_avisa_si_acaba_de_archivar(self):
        st = estado(last_archived_at=AHORA - 60)
        self.assertNotIn("sin_archivar", self.claves(st))

    def test_no_avisa_si_nunca_han_llegado_eventos(self):
        """Un sistema recién puesto, o unas cámaras tranquilas, no son una avería."""
        st = estado(last_archived_at=0, mqtt={"connected": True, "events": 0})
        self.assertNotIn("sin_archivar", self.claves(st))

    def test_no_avisa_recien_arrancado(self):
        """Tras un apagón largo, lo último archivado es viejo por fuerza: se da
        media hora para que lleguen eventos."""
        st = estado(last_archived_at=AHORA - 60 * HORA, uptime=60.0)
        self.assertNotIn("sin_archivar", self.claves(st))

    def test_avisa_aunque_se_haya_reiniciado(self):
        """El caso del 28 de octubre: 63 horas sin un evento. Reiniciar no puede
        poner la cuenta a cero."""
        st = estado(last_archived_at=AHORA - 60 * HORA, uptime=HORA)
        self.assertIn("sin_archivar", self.claves(st))

    def test_no_avisa_si_mqtt_esta_caido(self):
        """Ya lo cubre el aviso de MQTT; duplicarlo solo añade ruido."""
        st = estado(last_archived_at=AHORA - 5 * HORA, mqtt=CAIDO)
        c = self.claves(st)
        self.assertIn("mqtt", c)
        self.assertNotIn("sin_archivar", c)


class TestAnuncios(unittest.TestCase):
    def motor(self):
        recibidos = []
        return AlertEngine(publish=recibidos.append, remind=6 * HORA), recibidos

    def test_anuncia_al_aparecer_y_solo_una_vez(self):
        e, rec = self.motor()
        st = estado(counters=DESCARTA)
        e.update(st, prevision(), now=AHORA)
        e.update(st, prevision(), now=AHORA + 60)
        self.assertEqual(len(rec), 1)

    def test_recuerda_pasado_un_tiempo(self):
        e, rec = self.motor()
        e.update(estado(counters=DESCARTA), prevision(), now=AHORA)
        # La última actividad avanza con el reloj: si se dejara fija, a las siete
        # horas saltaría además el aviso de "no se archiva nada" —correctamente—
        # y este test dejaría de medir lo que quiere medir.
        t = AHORA + 7 * HORA - 60
        despues = estado(counters={"dropped": 1, "last_dropped_at": t},
                         last_archived_at=t)
        e.update(despues, prevision(), now=AHORA + 7 * HORA)
        self.assertEqual([a["key"] for a in rec], ["cola_llena", "cola_llena"])

    def test_anuncia_la_resolucion(self):
        """Sin esto, quien recibió el primer aviso nunca sabe si se arregló."""
        e, rec = self.motor()
        e.update(estado(counters=DESCARTA), prevision(), now=AHORA)
        e.update(estado(), prevision(), now=AHORA + 60)
        self.assertEqual(len(rec), 2)
        self.assertTrue(rec[0]["active"])
        self.assertFalse(rec[1]["active"])

    def test_los_activos_se_pueden_consultar(self):
        e, _ = self.motor()
        e.update(estado(counters=DESCARTA), prevision(), now=AHORA)
        self.assertEqual([a["key"] for a in e.current], ["cola_llena"])

    def test_una_advertencia_se_dice_una_vez(self):
        e, rec = self.motor()
        for h in (0, 7, 14):
            t = AHORA + h * HORA
            e.update(estado(failures={"unreviewed": 1}, last_archived_at=t),
                     prevision(), now=t)
        self.assertEqual([a["severity"] for a in rec], ["aviso"])

    def test_si_la_advertencia_empeora_se_avisa_en_el_acto(self):
        e, rec = self.motor()
        e.update(estado(failures={"unreviewed": 1}), prevision(), now=AHORA)
        e.update(estado(failures={"unreviewed": 12}), prevision(), now=AHORA + 30)
        self.assertEqual([a["severity"] for a in rec], ["aviso", "grave"])

    def test_un_fallo_al_publicar_no_rompe_nada(self):
        def revienta(_):
            raise RuntimeError("sin broker")
        e = AlertEngine(publish=revienta)
        e.update(estado(counters=DESCARTA), prevision(), now=AHORA)
        self.assertEqual(len(e.current), 1)


if __name__ == "__main__":
    unittest.main()
