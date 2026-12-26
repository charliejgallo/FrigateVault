"""Cambiar usuarios y contraseñas desde el panel: que se prueben antes, que no se
filtren y que un fallo no deje el servicio sin las que funcionaban."""

import contextlib
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from frigatevault import api, config, mqtt, smb  # noqa: E402
from frigatevault.auth import SessionStore, hash_password, verify_password  # noqa: E402
from frigatevault.service import Service  # noqa: E402


class Broker:
    """El mínimo de MQTT 3.1.1: acepta un usuario y contesta a las suscripciones."""

    def __init__(self, usuario="u", clave="buena"):
        self.buena, self.entradas, self.publicado = (usuario, clave), [], []
        self.s = socket.create_server(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self._aceptar, daemon=True).start()

    def _aceptar(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self._cliente, args=(c,), daemon=True).start()

    def _cliente(self, c):
        f = c.makefile("rb")

        def cadena(b, i):
            n = int.from_bytes(b[i:i + 2], "big")
            return b[i + 2:i + 2 + n], i + 2 + n
        try:
            while (t := f.read(1)):
                n = desp = 0
                while True:
                    b = f.read(1)[0]
                    n |= (b & 127) << desp
                    desp += 7
                    if b < 128:
                        break
                d, tipo = f.read(n), t[0] >> 4
                if tipo == 1:
                    marcas, i = d[7], 10
                    _, i = cadena(d, i)
                    if marcas & 4:
                        _, i = cadena(d, i)
                        _, i = cadena(d, i)
                    u = p = b""
                    if marcas & 128:
                        u, i = cadena(d, i)
                    if marcas & 64:
                        p, i = cadena(d, i)
                    quien = (u.decode(), p.decode())
                    self.entradas.append(quien)
                    c.sendall(bytes([0x20, 2, 0, 0 if quien == self.buena else 5]))
                    if quien != self.buena:
                        c.close()
                        return
                elif tipo == 8:
                    c.sendall(bytes([0x90, 3]) + d[:2] + b"\x01")
                elif tipo == 3:
                    tema, i = cadena(d, 0)
                    qos = (t[0] >> 1) & 3
                    if qos:
                        c.sendall(bytes([0x40, 2]) + d[i:i + 2])
                        i += 2
                    self.publicado.append((tema.decode(), d[i:].decode()))
                elif tipo == 14:
                    return
        except (OSError, IndexError, ValueError):
            pass

    def cerrar(self):
        # En Linux, `close` no despierta al que está en `accept`, que atendería a uno más.
        with contextlib.suppress(OSError):
            self.s.shutdown(socket.SHUT_RDWR)
        self.s.close()


def hasta(cond, t=5.0):
    fin = time.time() + t
    while time.time() < fin:
        if cond():
            return True
        time.sleep(0.02)
    return False


class TestMqtt(unittest.TestCase):
    def setUp(self):
        self.b = Broker()
        self.addCleanup(self.b.cerrar)

    def cfg(self, clave, usuario="u"):
        return mqtt.MqttConfig("127.0.0.1", self.b.port, usuario, clave)

    def test_acepta_la_buena_y_rechaza_la_mala(self):
        mqtt.check_login(self.cfg("buena"))
        with self.assertRaisesRegex(mqtt.MqttError, "rechazó"):
            mqtt.check_login(self.cfg("mala"))

    def test_sin_servidor_se_dice_que_no_conecta(self):
        self.b.cerrar()
        with self.assertRaisesRegex(mqtt.MqttError, "no se pudo conectar"):
            mqtt.check_login(self.cfg("buena"), timeout=2)

    def test_el_que_escucha_vuelve_con_la_nueva(self):
        lis = mqtt.EventListener(self.cfg("buena"), lambda ev: None,
                                 will=mqtt.Will("fv/availability"))
        lis.start()
        self.addCleanup(lis.stop)
        self.assertTrue(lis.wait_connected(5))
        self.b.buena = ("otro", "nueva")
        lis.set_login(self.cfg("nueva", "otro"))
        self.assertTrue(lis.wait_connected(5))
        self.assertEqual(self.b.entradas, [("u", "buena"), ("otro", "nueva")])
        self.assertIsNone(lis.down_since)
        # Home Assistant la vuelve a ver en línea, y se puede seguir publicando.
        self.assertTrue(hasta(lambda: self.b.publicado[-1:] == [("fv/availability", "online")]))
        self.assertTrue(lis.publish("fv/x", "1"))
        self.assertTrue(hasta(lambda: ("fv/x", "1") in self.b.publicado))


class TestSmb(unittest.TestCase):
    def setUp(self):
        self.viejo = smb.SmbConfig("h", "media", "u", "vieja")
        self.nuevo = smb.SmbConfig("h", "media", "u", "nueva")
        self.c = smb.SmbClient(self.viejo)
        self.lib = mock.patch.object(smb, "smbclient").start()
        self.addCleanup(mock.patch.stopall)

    def test_no_reutiliza_la_sesion_abierta(self):
        """Con la caché común, la librería daría por buena cualquier contraseña."""
        self.c.check_login(self.nuevo, "frigate")
        reg, lst = self.lib.register_session.call_args, self.lib.listdir.call_args
        self.assertEqual(reg.kwargs["password"], "nueva")
        self.assertIsInstance(reg.kwargs["connection_cache"], dict)
        self.assertIs(reg.kwargs["connection_cache"], lst.kwargs["connection_cache"])
        self.assertIs(self.lib.delete_session.call_args.kwargs["connection_cache"],
                      reg.kwargs["connection_cache"])
        self.assertIs(self.c.cfg, self.viejo)

    def test_cada_fallo_dice_lo_suyo(self):
        class Rechazo(Exception):
            status = 0xC000006D
        for error, clase in ((Rechazo(), smb.SmbLoginError),
                             (smb.SMBAuthenticationError("x"), smb.SmbLoginError),
                             (ValueError("sin red"), smb.SmbUnavailable)):
            self.lib.register_session.side_effect = error
            with self.assertRaises(clase):
                self.c.check_login(self.nuevo)
        self.lib.register_session.side_effect = None
        self.lib.listdir.side_effect = PermissionError(13, "no")
        with self.assertRaisesRegex(smb.SmbLoginError, "no puede leer"):
            self.c.check_login(self.nuevo)

    def test_la_siguiente_operacion_abre_con_la_nueva(self):
        self.c.set_login(self.nuevo)
        self.lib.delete_session.assert_called_once()
        self.lib.listdir.return_value = ["a"]
        self.assertEqual(self.c.listdir("x"), ["a"])
        self.assertEqual(self.lib.register_session.call_args.kwargs["password"], "nueva")


class TestPanel(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.path = os.path.join(d, "config.json")
        self.b = Broker()
        self.addCleanup(self.b.cerrar)
        config.write({
            "smb": {"host": "h", "share": "media", "username": "u", "password": "SMBVIEJA"},
            "mqtt": {"host": "127.0.0.1", "port": self.b.port, "username": "u",
                     "password": "buena"},
            "nas": {"archive_dir": d}, "db_path": os.path.join(d, "v.db"),
            "dropbox": {"enabled": False, "tokens_path": os.path.join(d, "t.json")},
            "auth": {"password_hash": hash_password("panel-1")}}, self.path)
        self.svc = Service(config.load(self.path))
        self.addCleanup(self.svc.store.close)
        mock.patch.dict(api._state, {"service": self.svc, "config_path": self.path}).start()
        mock.patch.object(api, "sessions", SessionStore()).start()
        self.addCleanup(mock.patch.stopall)
        self.http = TestClient(api.app)      # sin `with`: no arranca el servicio
        self.http.cookies.set(api.COOKIE, api.sessions.create())

    def raw(self):
        with open(self.path) as f:
            return json.load(f)

    def cambiar(self, **kw):
        return self.http.put("/api/connection", json=kw)

    def test_mqtt_se_guarda_si_funciona(self):
        self.b.buena = ("u", "NUEVA")
        r = self.cambiar(which="mqtt", username=" u ", password="NUEVA")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("NUEVA", r.text)
        self.assertEqual(self.raw()["mqtt"]["password"], "NUEVA")
        self.assertEqual(self.raw()["mqtt"]["port"], self.b.port)
        self.assertEqual(self.raw()["smb"]["password"], "SMBVIEJA")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(config.load(self.path).mqtt.password, "NUEVA")

    def test_si_no_funciona_no_se_toca_nada(self):
        antes = self.raw()
        r = self.cambiar(which="mqtt", username="u", password="mala")
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("mala", r.text)
        with mock.patch.object(self.svc.smb, "check_login", side_effect=smb.SmbLoginError("x")):
            self.assertEqual(self.cambiar(which="smb", username="u", password="z").status_code, 400)
        self.assertEqual(self.raw(), antes)
        self.assertEqual(self.svc.cfg.mqtt.password, "buena")
        self.assertEqual(self.svc.smb.cfg.password, "SMBVIEJA")

    def test_smb_vacia_conserva_la_guardada_y_se_aplica(self):
        with mock.patch.object(self.svc.smb, "check_login") as prueba, \
                mock.patch.object(self.svc.smb, "ping"), mock.patch.object(smb, "smbclient"):
            r = self.cambiar(which="smb", username="otro")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(prueba.call_args.args[0].password, "SMBVIEJA")
        self.assertEqual(self.svc.smb.cfg.username, "otro")
        self.assertEqual(self.svc.cfg.smb.username, "otro")     # lo usan los otros shares
        self.assertEqual(self.raw()["smb"]["username"], "otro")
        self.assertEqual(self.cambiar(which="smb", username=" ").status_code, 400)

    def test_la_del_panel(self):
        def pedir(actual, nueva):
            return self.http.post("/api/password", json={"current": actual, "new": nueva})
        # Un 401 haría que el panel se recargara en vez de decir qué pasa.
        self.assertEqual(pedir("no-es", "panel-2").status_code, 403)
        self.assertEqual(pedir("panel-1", "abc").status_code, 400)
        self.assertEqual(pedir("panel-1", "panel-2").status_code, 200)
        self.assertTrue(verify_password("panel-2", self.raw()["auth"]["password_hash"]))
        self.assertEqual(self.http.get("/api/config").status_code, 200)

    def test_sin_sesion_no_se_puede(self):
        self.http.cookies.clear()
        self.assertEqual(self.cambiar(which="mqtt", username="u", password="buena").status_code, 401)

    def test_guardar_otros_ajustes_no_devuelve_las_viejas(self):
        self.b.buena = ("u", "NUEVA")
        self.cambiar(which="mqtt", username="u", password="NUEVA")
        c = self.http.get("/api/config").json()
        self.assertEqual(self.http.put("/api/config", json=c).status_code, 200)
        self.http.post("/api/password", json={"current": "panel-1", "new": "panel-2"})
        self.assertEqual(self.raw()["mqtt"]["password"], "NUEVA")


if __name__ == "__main__":
    unittest.main()
