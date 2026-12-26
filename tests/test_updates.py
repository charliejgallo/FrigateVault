"""Versiones: avisar de una nueva, copiar antes de estrenarla y publicarla bien."""

from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from frigatevault import api, backup
from frigatevault.db import Store
from frigatevault.ha import HaDiscovery
from frigatevault.updates import CADA, REPO, SI_FALLA, UpdateChecker, parse
from frigatevault.version import VERSION

from tests import test_failures

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def release(tag="v1.2.0", **kw):
    return {"tag_name": tag, "body": "- Algo\r\n- Más", "html_url": f"{REPO}/releases/tag/{tag}"} | kw


class TestAviso(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, "t.db"))
        self.respuesta = httpx.Response(200, json=release())
        self.pedidas = []

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir)

    def checker(self, **kw):
        def responde(req):
            self.pedidas.append(req)
            if isinstance(self.respuesta, Exception):
                raise self.respuesta
            return self.respuesta
        return UpdateChecker(self.store, **({"current": "1.0.0"} | kw),
                             transport=httpx.MockTransport(responde))

    def test_compara_numeros_y_no_letras(self):
        self.assertGreater(parse("v1.10.0"), parse("1.9.3"))
        for raro in ("", "latest", "1.0", "v1.0.0-beta", None):
            self.assertIsNone(parse(raro))

    def test_avisa_de_la_nueva_y_solo_de_la_nueva(self):
        for actual, hay in (("1.0.0", True), ("1.2.0", False), ("1.10.0", False)):
            u = self.checker(current=actual)
            u.step(now=1e6)
            self.assertEqual(u.status()["available"], hay, actual)
        s = self.checker().status()
        self.assertEqual((s["latest"], s["notes"]), ("1.2.0", "- Algo\n- Más"))

    def test_una_vez_al_dia_tambien_entre_reinicios(self):
        u = self.checker()
        self.assertTrue(u.step(now=1e6))
        self.assertFalse(u.step(now=1e6 + 60))
        self.assertFalse(self.checker().step(now=1e6 + CADA - 1))
        self.assertTrue(self.checker().step(now=1e6 + CADA))

    def test_sin_internet_no_pasa_nada(self):
        u = self.checker()
        u.step(now=1e6)
        t = 1e6 + CADA
        for r in (httpx.ConnectError("x"), httpx.Response(403), httpx.Response(200, text="<html>"),
                  httpx.Response(200, json=[]), httpx.Response(200, json=release("nightly"))):
            self.respuesta = r
            self.assertTrue(u.step(now=t))
            self.assertFalse(u.step(now=t + SI_FALLA - 1), "no se insiste")
            self.assertTrue(u.status()["available"], "lo que ya se sabía sigue")
            t += SI_FALLA

    def test_apagado_no_pregunta(self):
        u = self.checker(enabled=False)
        self.assertFalse(u.step(now=1e6))
        self.assertEqual((self.pedidas, u.status()["available"]), ([], False))

    def test_no_cuenta_nada_de_la_instalacion(self):
        self.checker().step(now=1e6)
        r = self.pedidas[0]
        self.assertEqual((r.method, r.url.query, r.headers["user-agent"]),
                         ("GET", b"", "FrigateVault"))

    def test_el_enlace_solo_puede_llevar_al_proyecto(self):
        self.respuesta = httpx.Response(200, json=release(html_url="javascript:alert(1)"))
        u = self.checker()
        u.step(now=1e6)
        self.assertEqual(u.status()["url"], REPO + "/releases")

    def test_home_assistant(self):
        dicho = {}
        ha = HaDiscovery(lambda t, p, retain=False: dicho.update({t: p}) or True)
        ha.announce()
        u = self.checker()
        self.respuesta = httpx.Response(200, json=release(body="x" * 900))
        ha.publish_update(u.status())
        d = json.loads(dicho["frigatevault/update"])
        self.assertEqual(d["installed_version"], d["latest_version"], "sin saber, al día")
        u.step(now=1e6)
        ha.publish_update(u.status())
        d = json.loads(dicho["frigatevault/update"])
        self.assertEqual((d["latest_version"], len(d["release_summary"])), ("1.2.0", 255))
        cfg = json.loads(dicho["homeassistant/update/frigatevault/version/config"])
        self.assertEqual(cfg["state_topic"], "frigatevault/update")
        self.assertNotIn("command_topic", cfg)

        dicho.clear()
        ha = HaDiscovery(lambda t, p, retain=False: dicho.update({t: p}) or True, updates=False)
        ha.announce()
        self.assertFalse(ha.publish_update(u.status()))
        self.assertFalse([t for t in dicho if "update" in t])


class TestCopia(test_failures.Caso):
    def setUp(self):
        super().setUp()
        self.svc.pipeline.process(self.grabar())
        self.config = os.path.join(self.dir, "config.json")
        with open(self.config, "w") as f:
            f.write('{"smb": "secreto"}')

    def copiar(self, version):
        return backup.before_upgrade(self.svc.cfg, self.config, version=version)

    def estrenar(self, version):
        d = self.copiar(version)
        self.svc.store.set_state(backup.CLAVE, version)
        return d

    def test_copia_una_vez_por_version_y_se_puede_abrir(self):
        d = self.estrenar("1.0.0")          # viene de una sin número
        self.assertEqual(os.path.basename(d), "before-1.0.0")
        self.assertEqual(self.copiar("1.0.0"), "", "reiniciar no copia")
        con = sqlite3.connect(os.path.join(d, "frigatevault.db"))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        con.close()
        self.assertTrue(os.path.exists(os.path.join(d, "config.json")))
        for f in os.listdir(d):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, f)).st_mode), 0o600, f)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_si_la_nueva_se_cae_en_bucle_no_pisa_la_copia_buena(self):
        d = self.copiar("1.1.0")
        antes = os.stat(os.path.join(d, "frigatevault.db")).st_mtime_ns
        self.assertEqual(self.copiar("1.1.0"), "")
        self.assertEqual(os.stat(os.path.join(d, "frigatevault.db")).st_mtime_ns, antes)

    def test_guarda_las_dos_ultimas_y_no_toca_lo_ajeno(self):
        raiz = os.path.join(self.dir, "backups")
        os.makedirs(os.path.join(raiz, "before-mudanza"))
        for v in ("1.0.0", "1.1.0", "1.2.0"):
            os.utime(self.estrenar(v), (parse(v)[1], parse(v)[1]))
        self.assertEqual(sorted(os.listdir(raiz)),
                         ["before-1.1.0", "before-1.2.0", "before-mudanza"])

    def test_sin_sitio_se_arranca_igual(self):
        with mock.patch.object(backup.shutil, "disk_usage",
                               return_value=mock.Mock(free=1000)):
            self.assertEqual(self.copiar("2.0.0"), "")
        with mock.patch.object(backup.os, "replace", side_effect=OSError("x")):
            self.assertEqual(self.copiar("2.0.0"), "")
        self.assertEqual(os.listdir(os.path.join(self.dir, "backups")), [])

    def test_instalacion_nueva_no_copia(self):
        self.svc.cfg.db_path = os.path.join(self.dir, "nohay.db")
        self.assertEqual(self.copiar("1.0.0"), "")
        self.assertFalse(os.path.exists(self.svc.cfg.db_path))

    def test_se_copia_antes_de_abrir_y_se_apunta_despues(self):
        """El arranque de verdad, con el servicio de mentira."""
        orden = []
        svc = mock.Mock()
        svc.store.set_state.side_effect = lambda k, v: orden.append((k, v))
        with mock.patch.object(api.cfgmod, "load", return_value=self.svc.cfg), \
             mock.patch.object(api.backup, "before_upgrade",
                               side_effect=lambda *a: orden.append("copia")), \
             mock.patch.object(api, "Service",
                               side_effect=lambda *a, **k: orden.append("abre") or svc):
            with TestClient(api.app):
                pass
        self.assertEqual(orden, ["copia", "abre", ("app_version", VERSION)])


class TestPublicacion(unittest.TestCase):
    """Lo que leen ZimaOS y el release tiene que cuadrar con el código."""

    def leer(self, *p):
        with open(os.path.join(RAIZ, *p), encoding="utf-8") as f:
            return f.read()

    def test_ficha_de_la_tienda(self):
        y = self.leer("Apps", "FrigateVault", "docker-compose.yml")
        self.assertRegex(y, r"(?m)^name: frigatevault$")
        self.assertRegex(y, r"(?m)^  store_app_id: frigatevault$")
        self.assertRegex(y, r"(?m)^  is_uncontrolled: false$")
        v = re.search(r"(?m)^    image: ghcr\.io/charliejgallo/frigatevault:(\S+)$", y)[1]
        self.assertLessEqual(parse(v), parse(VERSION), "no se ofrece lo que no está publicado")
        self.assertRegex(y, rf"(?m)^  version: '{re.escape(v)}'$")
        self.assertNotIn("$", y, "ZimaOS sustituye las variables")
        for secreto in ("FV_SMB_PASS", "FV_MQTT_PASS", "FV_PASSWORD"):
            self.assertRegex(y, rf"(?m)^      {secreto}: ''$")

    def test_ofrecer_una_version_solo_cambia_lo_suyo(self):
        ruta = os.path.join(RAIZ, "tools", "store_version.py")
        offer = runpy.run_path(ruta)["offer"]
        y = self.leer("Apps", "FrigateVault", "docker-compose.yml")
        n = offer(y, "9.8.7", "- Una\n\n- Dos: \\1\n", "2030-01-02")
        i = n.index("  version:")
        self.assertEqual(n[i:], "  version: '9.8.7'\n  update_at: '2030-01-02'\n  release_notes:\n"
                                "    en_US: |\n      - Una\n\n      - Dos: \\1\n")
        self.assertIn("frigatevault:9.8.7\n", n)
        sin = lambda t: re.sub(r"frigatevault:\d\S+", "", t[:t.index("  version:")])
        self.assertEqual(sin(n), sin(y))
        self.assertEqual(offer(n, "9.8.7", "- Una\n\n- Dos: \\1", "2030-01-02"), n)

    def test_la_version_tiene_sus_novedades(self):
        self.assertIsNotNone(parse(VERSION))
        self.assertRegex(self.leer("CHANGELOG.md"), rf"(?m)^## {re.escape(VERSION)}$")
