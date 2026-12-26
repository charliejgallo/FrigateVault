"""Pruebas del arranque por variables de entorno.

En un contenedor no hay nadie que edite un JSON antes del primer arranque, así
que la configuración tiene que poder entrar entera por el entorno. Es también
como CasaOS pide los datos al instalar.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import contextmanager

from frigatevault import i18n
from frigatevault import config as cfgmod


def tearDownModule():
    # Una instalación nueva arranca en inglés, y el idioma es del proceso entero.
    i18n.set_language("es")


@contextmanager
def entorno(**kw):
    previos = {k: os.environ.get(k) for k in kw}
    os.environ.update({k: str(v) for k, v in kw.items()})
    try:
        yield
    finally:
        for k, v in previos.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestBootstrap(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "sub", "config.json")

    def minimo(self, **extra):
        base = {"FV_SMB_HOST": "192.0.2.10", "FV_SMB_USER": "u", "FV_SMB_PASS": "p"}
        base.update(extra)
        return base

    def test_sin_variables_no_inventa_nada(self):
        with entorno(FV_SMB_HOST=""):
            os.environ.pop("FV_SMB_HOST")
            self.assertFalse(cfgmod.bootstrap(self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_crea_la_configuracion(self):
        with entorno(**self.minimo()):
            self.assertTrue(cfgmod.bootstrap(self.path))
        cfg = cfgmod.load(self.path)
        self.assertEqual(cfg.smb.host, "192.0.2.10")
        self.assertEqual(cfg.mqtt.host, "192.0.2.10")   # cae al mismo host

    def test_no_pisa_una_configuracion_existente(self):
        """Reiniciar el contenedor no puede borrar lo ajustado desde el panel."""
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"smb": {"host": "otro", "share": "s", "username": "u",
                               "password": "p"}}, f)
        with entorno(**self.minimo()):
            self.assertFalse(cfgmod.bootstrap(self.path))
        self.assertEqual(cfgmod.load(self.path).smb.host, "otro")

    def test_credenciales_con_permisos_restringidos(self):
        with entorno(**self.minimo()):
            cfgmod.bootstrap(self.path)
        self.assertEqual(oct(os.stat(self.path).st_mode)[-3:], "600")

    def test_listas_separadas_por_comas(self):
        with entorno(**self.minimo(FV_EXCLUDE_CAMERAS="Exterior01, Exterior02 ,",
                                   FV_LABELS="person,dog", FV_HOURS="22,23,0")):
            cfgmod.bootstrap(self.path)
        vf = cfgmod.load(self.path).video_filter
        self.assertEqual(vf.exclude_cameras, ["Exterior01", "Exterior02"])
        self.assertEqual(vf.labels, ["person", "dog"])
        self.assertEqual(vf.hours, [22, 23, 0])

    def test_booleanos_en_las_formas_habituales(self):
        for valor, esperado in (("0", False), ("false", False), ("no", False),
                                ("1", True), ("true", True)):
            d = tempfile.mkdtemp()
            p = os.path.join(d, "c.json")
            with entorno(**self.minimo(FV_KEEP_CLEAN=valor)):
                cfgmod.bootstrap(p)
            self.assertEqual(cfgmod.load(p).settings.keep_clean_copies, esperado,
                             f"con FV_KEEP_CLEAN={valor!r}")

    def test_el_tope_se_da_en_gib(self):
        with entorno(**self.minimo(FV_MAX_GIB="1500")):
            cfgmod.bootstrap(self.path)
        self.assertEqual(cfgmod.load(self.path).max_bytes_nas, 1500 * 1024 ** 3)

    def test_retenciones(self):
        with entorno(**self.minimo(FV_NAS_DAYS="60", FV_DROPBOX_DAYS="14")):
            cfgmod.bootstrap(self.path)
        cfg = cfgmod.load(self.path)
        self.assertEqual(cfg.retention_days_nas, 60)
        self.assertEqual(cfg.retention_days_dropbox, 14)
        self.assertEqual(cfg.validate(), [])

    def test_una_retencion_imposible_se_detecta(self):
        """Dropbox no puede retener más que el NAS, venga de donde venga."""
        with entorno(**self.minimo(FV_NAS_DAYS="7", FV_DROPBOX_DAYS="30")):
            cfgmod.bootstrap(self.path)
        problemas = cfgmod.load(self.path).validate()
        self.assertTrue(problemas)
        self.assertIn("Dropbox", problemas[0])

    def test_rutas_del_contenedor(self):
        with entorno(**self.minimo(FV_ARCHIVE_DIR="/archive", FV_DB_PATH="/config/v.db",
                                   FV_DROPBOX_TOKENS="/config/t.json")):
            cfgmod.bootstrap(self.path)
        cfg = cfgmod.load(self.path)
        self.assertEqual(cfg.settings.archive_dir, "/archive")
        self.assertEqual(cfg.db_path, "/config/v.db")
        self.assertEqual(cfg.dropbox_tokens_path, "/config/t.json")


if __name__ == "__main__":
    unittest.main()


class TestContrasenaDesdeElEntorno(unittest.TestCase):
    """La variable pone contraseña a una instalación ya en marcha, pero no pisa
    la que se haya puesto desde el panel."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "config.json")

    def base(self, **extra):
        d = {"FV_SMB_HOST": "h", "FV_SMB_USER": "u", "FV_SMB_PASS": "p"}
        d.update(extra)
        return d

    def test_la_pone_si_no_habia(self):
        from frigatevault.auth import verify_password
        with entorno(**self.base()):
            cfgmod.bootstrap(self.path)
        with entorno(**self.base(FV_PASSWORD="unaclave")):
            cfg = cfgmod.load(self.path)
        self.assertTrue(cfg.auth_required)
        self.assertTrue(verify_password("unaclave", cfg.password_hash))

    def test_no_pisa_la_que_ya_hay(self):
        """Quien la cambie desde el panel no debe vérsela revertida al reiniciar."""
        from frigatevault.auth import verify_password
        with entorno(**self.base()):
            cfgmod.bootstrap(self.path)
            cfg = cfgmod.load(self.path)
            cfg.set_password("la_del_panel", self.path)
        with entorno(**self.base(FV_PASSWORD="la_del_entorno")):
            cfg2 = cfgmod.load(self.path)
        self.assertTrue(verify_password("la_del_panel", cfg2.password_hash))
        self.assertFalse(verify_password("la_del_entorno", cfg2.password_hash))

    def test_sin_variable_el_panel_queda_abierto(self):
        with entorno(**self.base()):
            os.environ.pop("FV_PASSWORD", None)
            cfgmod.bootstrap(self.path)
            cfg = cfgmod.load(self.path)
        self.assertFalse(cfg.auth_required)

    def test_nunca_queda_en_claro_en_el_fichero(self):
        with entorno(**self.base(FV_PASSWORD="secretisima")):
            cfgmod.bootstrap(self.path)
            cfgmod.load(self.path)
        self.assertNotIn("secretisima", open(self.path).read())
