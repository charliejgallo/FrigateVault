"""Pruebas de la autenticación.

Lo que importa no es el modelo de permisos —hay una contraseña y punto— sino que
la contraseña no se pueda esquivar, no se guarde en claro y no se filtre por
detalles como cuánto tarda una comparación.
"""

from __future__ import annotations

import time
import unittest

from frigatevault.auth import (SessionStore, Throttle, hash_password,
                               verify_password)


class TestHash(unittest.TestCase):
    def test_verifica_la_correcta(self):
        h = hash_password("una contraseña larga")
        self.assertTrue(verify_password("una contraseña larga", h))

    def test_rechaza_las_demas(self):
        h = hash_password("secreta")
        for mala in ("Secreta", "secret", "secretaa", "", " secreta"):
            self.assertFalse(verify_password(mala, h), f"aceptó {mala!r}")

    def test_nunca_guarda_la_contrasena(self):
        h = hash_password("miclave")
        self.assertNotIn("miclave", h)

    def test_dos_hashes_de_lo_mismo_son_distintos(self):
        """Con sal: si no, dos usuarios con la misma clave se delatan."""
        self.assertNotEqual(hash_password("igual"), hash_password("igual"))

    def test_formato_reconocible(self):
        h = hash_password("x")
        algo, iters, salt, dk = h.split("$")
        self.assertEqual(algo, "pbkdf2")
        self.assertGreaterEqual(int(iters), 200_000)

    def test_un_hash_corrupto_no_revienta(self):
        for basura in ("", "xxx", "pbkdf2$", "pbkdf2$a$b$c", "otro$1$a$b"):
            self.assertFalse(verify_password("x", basura))


class TestSesiones(unittest.TestCase):
    def test_crear_y_validar(self):
        s = SessionStore()
        t = s.create()
        self.assertTrue(s.valid(t))

    def test_rechaza_las_inventadas(self):
        s = SessionStore()
        s.create()
        for malo in (None, "", "x" * 40):
            self.assertFalse(s.valid(malo))

    def test_los_tokens_no_son_adivinables(self):
        s = SessionStore()
        tokens = {s.create() for _ in range(50)}
        self.assertEqual(len(tokens), 50)
        self.assertGreaterEqual(min(len(t) for t in tokens), 32)

    def test_caducan(self):
        s = SessionStore(ttl=-1)
        self.assertFalse(s.valid(s.create()))

    def test_revocar_una(self):
        s = SessionStore()
        a, b = s.create(), s.create()
        s.revoke(a)
        self.assertFalse(s.valid(a))
        self.assertTrue(s.valid(b))

    def test_revocar_todas(self):
        """Es el sentido de cambiar la contraseña: si alguien tenía acceso,
        cambiarla sin revocar no le quita nada."""
        s = SessionStore()
        tokens = [s.create() for _ in range(3)]
        self.assertEqual(s.revoke_all(), 3)
        for t in tokens:
            self.assertFalse(s.valid(t))


class TestRetraso(unittest.TestCase):
    def test_el_primero_no_espera(self):
        self.assertEqual(Throttle().delay_for("1.1.1.1"), 0.0)

    def test_crece_con_los_fallos(self):
        t = Throttle()
        anteriores = []
        for _ in range(5):
            t.record_failure("1.1.1.1")
            anteriores.append(t.delay_for("1.1.1.1"))
        self.assertEqual(anteriores, sorted(anteriores))
        self.assertGreater(anteriores[-1], anteriores[0])

    def test_tiene_tope(self):
        """Retrasa, no bloquea: quien se equivocó no puede quedarse fuera."""
        t = Throttle(max_delay=8.0)
        for _ in range(40):
            t.record_failure("1.1.1.1")
        self.assertLessEqual(t.delay_for("1.1.1.1"), 8.0)

    def test_acertar_lo_borra(self):
        t = Throttle()
        for _ in range(4):
            t.record_failure("1.1.1.1")
        t.reset("1.1.1.1")
        self.assertEqual(t.delay_for("1.1.1.1"), 0.0)

    def test_cada_origen_por_su_cuenta(self):
        t = Throttle()
        for _ in range(4):
            t.record_failure("1.1.1.1")
        self.assertEqual(t.delay_for("2.2.2.2"), 0.0)


class TestRutasPublicas(unittest.TestCase):
    def test_solo_lo_imprescindible_es_publico(self):
        """Cada ruta abierta es una que hay que justificar."""
        from frigatevault.api import PUBLIC_PATHS
        self.assertEqual(PUBLIC_PATHS,
                         {"/healthz", "/api/login", "/api/auth",
                          "/icon.svg", "/favicon.ico",
                          "/i18n.js"})

    def test_el_estado_no_es_publico(self):
        """`/api/status` cuenta cuánto hay archivado y de qué cámaras."""
        from frigatevault.api import PUBLIC_PATHS
        for privada in ("/api/status", "/api/events", "/api/config", "/"):
            self.assertNotIn(privada, PUBLIC_PATHS)


if __name__ == "__main__":
    unittest.main()
