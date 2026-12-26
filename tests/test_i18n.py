"""Idiomas: que no falte ni sobre una frase, y que cambiar de idioma no rompa nada."""

import ast
import glob
import json
import os
import re
import string
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from frigatevault import api, config, health, i18n  # noqa: E402
from frigatevault.ha import SENSORS, HaDiscovery, build_state  # noqa: E402

RAIZ = os.path.join(os.path.dirname(__file__), "..", "frigatevault")
WEB = os.path.join(RAIZ, "web")


def leer(ruta):
    with open(ruta, encoding="utf-8") as f:
        return f.read()


def limpio(s):
    return re.sub(r"\s+", " ", s).strip()


def de_python():
    out = set()
    for ruta in glob.glob(os.path.join(RAIZ, "*.py")):
        for n in ast.walk(ast.parse(leer(ruta))):
            if (isinstance(n, ast.Call) and getattr(n.func, "id", "") in ("tr", "N_")
                    and n.args and isinstance(n.args[0], ast.Constant)):
                out.add(n.args[0].value)
    return out


def de_js():
    out = set()
    for ruta in glob.glob(os.path.join(WEB, "*.js")) + [os.path.join(WEB, "login.html")]:
        s = leer(ruta)
        for m in re.finditer(r"""\bT\((?:h\.state === 'problema' \? )?(?:'([^']*)'|"([^"]*)")""", s):
            out.add(m[1] if m[1] is not None else m[2])
    return out | {"Advertencia"}


class Textos(HTMLParser):
    """Lo mismo que recorre i18n.js: nodos de texto, `data-t` y placeholders."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.salta = set(), 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("placeholder"):
            self.out.add(a["placeholder"])
        if tag in ("script", "style", "title"):
            self.salta += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "title"):
            self.salta -= 1

    def handle_data(self, d):
        if limpio(d) and not self.salta:
            self.out.add(limpio(d))


def de_html():
    p = Textos()
    for f in ("index.html", "login.html"):
        s = leer(os.path.join(WEB, f))
        for m in re.finditer(r"<p[^>]* data-t>(.*?)</p>", s, re.S):
            p.out.add(limpio(m[1]))
        p.feed(re.sub(r"<p[^>]* data-t>.*?</p>", "", s, flags=re.S))
    # Nombres propios y signos: se ven igual en todos los idiomas.
    return p.out - {"FrigateVault", "—", "abc123def456", "0"}


def huecos(s):
    return sorted((n, e, c or "") for _, n, e, c in string.Formatter().parse(s) if n is not None)


class TestCatalogos(unittest.TestCase):
    def catalogos(self):
        for f in sorted(glob.glob(os.path.join(WEB, "i18n", "*.json"))):
            yield os.path.basename(f), json.loads(leer(f))

    def test_no_falta_ni_sobra_nada(self):
        usados = de_python() | de_js() | de_html()
        for nombre, c in self.catalogos():
            with self.subTest(nombre):
                self.assertEqual(sorted(usados - set(c["texts"])), [], "sin traducir")
                self.assertEqual(sorted(set(c["texts"]) - usados), [], "ya no se usan")

    def test_los_huecos_coinciden(self):
        """Un `{1}` de menos es un dato que desaparece; uno de más, un error."""
        for nombre, c in self.catalogos():
            for k, v in c["texts"].items():
                with self.subTest(f"{nombre}: {k}"):
                    self.assertEqual(huecos(k), huecos(v))
                    self.assertEqual(sorted(re.findall(r"<[^>]+>", k)),
                                     sorted(re.findall(r"<[^>]+>", v)))


class TestIdioma(unittest.TestCase):
    def tearDown(self):
        i18n.set_language("es")

    def caido(self):
        return {"uptime": 9999, "mqtt": {"connected": False, "down_since": 1}}

    def test_el_estado_sale_traducido(self):
        i18n.set_language("en")
        h = health.evaluate(self.caido(), now=1000)
        self.assertEqual(h.state, health.PROBLEM)       # por dentro no cambia
        self.assertEqual(h.reason, "no connection to Frigate (MQTT)")
        s = build_state(self.caido(), {}, {})
        self.assertEqual((s["estado"], s["problema"]), ("problem", "ON"))

    def test_nada_se_queda_sin_traducir(self):
        """Con cada texto cambiado por equis, lo que siga legible se escapó."""
        i18n._texts = {k: re.sub(r"[^\W\d_](?![^{]*\})", "x", k) for k in de_python()}
        i18n._texts["%d/%m %H:%M"] = "%d"
        AHORA, V = 10 * 86400, 1
        averias = [
            self.caido(),
            {"mqtt": {"down_since": V, "rejected": "R"}},
            {"mqtt": {"connected": True, "frigate_offline_since": V},
             "share": {"down_since": V}, "nas": {"down_since": V, "total": 100, "free": 1},
             "last_purge": {"errors": ["E"]}, "counters": {"last_dropped_at": AHORA},
             "cloud": {"needs_authorization": True, "full_since": V, "down_since": V,
                         "pending": 999, "queue_growth": {"growing": True}}},
            {"mqtt": {"connected": True}, "uptime": 99999, "last_archived_at": V},
            {"failures": {"unreviewed": 99, "burst": 99, "last_day": 99, "events_last_day": 99}},
            {"failures": {"unreviewed": 1, "latest": {"camera": "C", "event_time": V}}},
            {}, {"uptime": 1},
        ]
        for st in averias:
            h = health.evaluate(st, now=AHORA)
            for t in [h.reason] + [x for i in h.issues for x in (i.short, i.title, i.detail)]:
                with self.subTest(t):
                    # El nombre del servicio es un dato, no un texto por traducir.
                    t = t.replace("Dropbox", "")
                    self.assertNotRegex(re.sub(r"\d (h|min)\b", "", t), r"[a-wyzáéíóúñ]")

    def test_un_idioma_desconocido_no_impide_arrancar(self):
        self.assertEqual(i18n.set_language("xx"), "es")

    def anuncio(self):
        out = {}
        HaDiscovery(lambda t, p, retain: out.update({t: json.loads(p)}) or True).announce()
        return out

    def test_en_espanol_las_entidades_conservan_su_nombre(self):
        a = self.anuncio()["homeassistant/sensor/frigatevault/estado/config"]
        self.assertEqual(a["default_entity_id"], "sensor.frigatevault_estado")
        self.assertEqual(a["name"], "Estado")

    def test_en_ingles_el_unique_id_es_el_mismo(self):
        """Si cambiara, HA crearía otra entidad y dejaría muerta la primera."""
        es = self.anuncio()
        i18n.set_language("en")
        en = self.anuncio()
        self.assertEqual({t: c["unique_id"] for t, c in es.items()},
                         {t: c["unique_id"] for t, c in en.items()})
        a = en["homeassistant/sensor/frigatevault/estado/config"]
        self.assertEqual(a["default_entity_id"], "sensor.frigatevault_state")
        self.assertEqual(len({s.slug for s in SENSORS}), len(SENSORS))


class TestAjuste(unittest.TestCase):
    """Cambiarlo desde el panel: se guarda, se aplica y se vuelve a anunciar."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ruta = os.path.join(self.dir, "config.json")
        with open(self.ruta, "w") as f:
            json.dump({"smb": {"host": "h", "share": "s", "username": "u", "password": "p"}}, f)
        self.cfg = config.load(self.ruta)
        self.ha = mock.Mock(announced=True)
        p = mock.patch.dict(api._state, service=mock.Mock(cfg=self.cfg, ha=self.ha),
                            config_path=self.ruta)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(i18n.set_language, "es")

    def cuerpo(self, **kw):
        return api.ConfigIn(**{**api.get_config(), **kw})

    def test_una_instalacion_anterior_sigue_en_espanol(self):
        self.assertEqual(self.cfg.language, "es")

    def test_se_guarda_y_se_aplica(self):
        api.put_config(self.cuerpo(language="en"))
        self.assertEqual(i18n.language(), "en")
        self.assertFalse(self.ha.announced)
        self.assertIn('"All good"', api.i18n_js().body.decode())
        self.assertEqual(config.load(self.ruta).language, "en")

    def test_sin_decir_nada_no_cambia(self):
        api.put_config(self.cuerpo(language=None))
        self.assertTrue(self.ha.announced)
        self.assertNotIn("language", json.loads(leer(self.ruta)))

    def test_uno_desconocido_se_rechaza(self):
        with self.assertRaises(api.HTTPException):
            api.put_config(self.cuerpo(language="../en"))


if __name__ == "__main__":
    unittest.main()
