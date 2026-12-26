"""Pruebas del cliente SMB que no necesitan servidor.

La que importa es `test_fallo_de_red_no_se_disfraza_de_vacio`: `missing_ok`
existe para no gastar el backoff en las horas sin grabación, pero si además se
tragara los fallos de conexión, un corte de red se convertiría en vídeos que
faltan sin que nadie se entere.
"""

from __future__ import annotations

import errno
import unittest

from frigatevault.smb import SmbClient, SmbConfig, SmbError, SmbNotFound


class TestErrores(unittest.TestCase):
    def cliente(self) -> SmbClient:
        # Sin reintentos ni espera: aquí se prueba la clasificación del error.
        return SmbClient(SmbConfig("192.0.2.1", "share", "u", "p"),
                         retries=1, backoff=0.0)

    def test_no_existe_es_un_tipo_aparte(self):
        self.assertTrue(issubclass(SmbNotFound, SmbError))

    def test_enoent_se_clasifica_como_no_encontrado(self):
        c = self.cliente()
        def falla():
            raise OSError(errno.ENOENT, "No such file")
        with self.assertRaises(SmbNotFound):
            c._retry("prueba", falla)

    def test_fallo_de_red_no_se_disfraza_de_vacio(self):
        c = self.cliente()
        def cae():
            raise OSError(errno.ECONNRESET, "Connection reset")
        # Aunque el llamante pida missing_ok, un fallo de conexión debe subir.
        with self.assertRaises(SmbError) as ctx:
            c._retry("listdir(x)", cae)
        self.assertNotIsInstance(ctx.exception, SmbNotFound)

    def test_reintenta_los_fallos_transitorios(self):
        c = SmbClient(SmbConfig("h", "s", "u", "p"), retries=3, backoff=0.0)
        intentos = {"n": 0}
        def inestable():
            intentos["n"] += 1
            if intentos["n"] < 3:
                raise OSError(errno.EAGAIN, "temporal")
            return "bien"
        self.assertEqual(c._retry("prueba", inestable), "bien")
        self.assertEqual(intentos["n"], 3)

    def test_no_reintenta_lo_que_no_existe(self):
        c = SmbClient(SmbConfig("h", "s", "u", "p"), retries=5, backoff=0.0)
        intentos = {"n": 0}
        def no_esta():
            intentos["n"] += 1
            raise OSError(errno.ENOENT, "No such file")
        with self.assertRaises(SmbNotFound):
            c._retry("prueba", no_esta)
        self.assertEqual(intentos["n"], 1, "gastó reintentos en un 'no existe'")


class TestRutas(unittest.TestCase):
    def test_unc(self):
        c = SmbClient(SmbConfig("192.0.2.10", "media", "u", "p"))
        self.assertEqual(c.unc(), r"\\192.0.2.10\media")
        self.assertEqual(c.unc("frigate/clips"), r"\\192.0.2.10\media\frigate\clips")
        self.assertEqual(c.unc("/frigate/clips/"), r"\\192.0.2.10\media\frigate\clips")

    def test_rechaza_rutas_que_intentan_salir(self):
        """El propio SMB confina al share —comprobado contra el servidor real—,
        pero no se delega en eso: es una garantía del servidor, no nuestra."""
        c = SmbClient(SmbConfig("h", "s", "u", "p"))
        for mala in ("../", "..", "frigate/../..", "a/../../b", "..\\x", "frigate/.."):
            with self.assertRaises(SmbError, msg=f"aceptó {mala!r}"):
                c.unc(mala)

    def test_normaliza_lo_inofensivo(self):
        c = SmbClient(SmbConfig("h", "s", "u", "p"))
        self.assertEqual(c.unc("frigate/clips"), r"\\h\s\frigate\clips")
        self.assertEqual(c.unc("/frigate/clips/"), r"\\h\s\frigate\clips")
        self.assertEqual(c.unc("./frigate"), r"\\h\s\frigate")
        self.assertEqual(c.unc(""), r"\\h\s")

    def test_repr_no_filtra_la_contrasena(self):
        cfg = SmbConfig("h", "s", "usuario", "CONTRASEÑA_SECRETA")
        self.assertNotIn("CONTRASEÑA_SECRETA", repr(cfg))
        self.assertNotIn("CONTRASEÑA_SECRETA", str(cfg))


if __name__ == "__main__":
    unittest.main()


class TestNegociacion(unittest.TestCase):
    """El repliegue a NTLM.

    Con las mismas credenciales, `pyspnego` negocia GSSAPI en la imagen Debian
    (donde están las bibliotecas de Kerberos) y falla contra un Samba doméstico,
    mientras que en macOS cae a NTLM y funciona. El entorno cambia el resultado,
    así que el repliegue tiene que ser automático.
    """

    def test_por_defecto_intenta_negociar_y_luego_ntlm(self):
        cfg = SmbConfig("h", "s", "u", "p")
        self.assertEqual(cfg.auth_protocol, "negotiate")

    def test_replica_a_ntlm_cuando_la_negociacion_falla(self):
        import smbclient
        usados = []
        original = smbclient.register_session

        def falso(host, **kw):
            usados.append(kw.get("auth_protocol"))
            if kw.get("auth_protocol") == "negotiate":
                raise ValueError("Unable to negotiate common mechanism")
            return None

        smbclient.register_session = falso
        try:
            SmbClient(SmbConfig("h", "s", "u", "p")).connect()
        finally:
            smbclient.register_session = original
        self.assertEqual(usados, ["negotiate", "ntlm"])

    def test_si_se_fuerza_un_protocolo_no_prueba_otro(self):
        import smbclient
        usados = []
        original = smbclient.register_session

        def falso(host, **kw):
            usados.append(kw.get("auth_protocol"))
            raise ValueError("no")

        smbclient.register_session = falso
        try:
            with self.assertRaises(SmbError):
                SmbClient(SmbConfig("h", "s", "u", "p", auth_protocol="ntlm")).connect()
        finally:
            smbclient.register_session = original
        self.assertEqual(usados, ["ntlm"])

    def test_reconecta_si_la_sesion_caduco(self):
        """`smbprotocol` reconecta por su cuenta pero renegocia desde cero y
        acaba en Kerberos, que aquí no existe. Hay que rehacer la sesión
        nosotros, que sí sabemos con qué protocolo funciona el servidor."""
        import smbclient
        c = SmbClient(SmbConfig("h", "s", "u", "p"), retries=3, backoff=0.0)
        conexiones = []
        original = smbclient.register_session
        smbclient.register_session = lambda host, **kw: conexiones.append(kw.get("auth_protocol"))

        intentos = {"n": 0}
        def caduca_una_vez():
            intentos["n"] += 1
            if intentos["n"] == 1:
                raise ValueError("Failed to authenticate with server: SpnegoError")
            return "listado"

        try:
            self.assertEqual(c._retry("listdir(x)", caduca_una_vez), "listado")
        finally:
            smbclient.register_session = original
        self.assertEqual(intentos["n"], 2, "no reintentó tras reconectar")
        self.assertTrue(conexiones, "no rehizo la sesión")

    def test_un_fallo_normal_no_reconecta(self):
        import smbclient
        c = SmbClient(SmbConfig("h", "s", "u", "p"), retries=2, backoff=0.0)
        conexiones = []
        original = smbclient.register_session
        smbclient.register_session = lambda host, **kw: conexiones.append(1)
        def falla():
            raise OSError(errno.ECONNRESET, "reset")
        try:
            with self.assertRaises(SmbError):
                c._retry("x", falla)
        finally:
            smbclient.register_session = original
        self.assertEqual(conexiones, [], "rehizo la sesión por un fallo de red")
