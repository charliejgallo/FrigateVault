"""Pruebas de la API que no necesitan servicio en marcha.

Las partes con servicio (estado, simulación, purga) se ejercitan de extremo a
extremo desde el panel; aquí se fijan las reglas que no deben depender de que
la interfaz las respete, porque un cliente cualquiera puede saltárselas.
"""

from __future__ import annotations

import unittest

from frigatevault.api import ConfigIn, FilterIn, SimulateIn, _jsonable, _config_out
from frigatevault.config import Config
from frigatevault.filters import VideoFilter
from frigatevault.mqtt import MqttConfig
from frigatevault.pipeline import Settings
from frigatevault.smb import SmbConfig


def cfg_ejemplo(**kw) -> Config:
    base = dict(
        smb=SmbConfig("h", "media", "usuario", "SECRETO"),
        mqtt=MqttConfig("h", 1883, "usuario", "SECRETO"),
        settings=Settings(archive_dir="/tmp/a"),
        video_filter=VideoFilter(exclude_cameras=["Exterior01"]),
    )
    base.update(kw)
    return Config(**base)


class TestSerializacion(unittest.TestCase):
    def test_infinito_se_marca_aparte(self):
        """`inf` no es JSON válido y se serializa como null, que en la interfaz
        se confunde con "no se sabe"."""
        out = _jsonable({"days_until_quota": float("inf"), "days_until_age": 30.0})
        self.assertIsNone(out["days_until_quota"])
        self.assertTrue(out["days_until_quota_unreachable"])
        self.assertEqual(out["days_until_age"], 30.0)
        self.assertNotIn("days_until_age_unreachable", out)

    def test_la_configuracion_nunca_expone_credenciales(self):
        out = _config_out(cfg_ejemplo())
        texto = repr(out)
        self.assertNotIn("SECRETO", texto)
        self.assertIn("media", texto)          # lo que sí es útil ver

    def test_expone_el_filtro_completo(self):
        out = _config_out(cfg_ejemplo())
        self.assertEqual(out["filter"]["exclude_cameras"], ["Exterior01"])


class TestValidacion(unittest.TestCase):
    def cuerpo(self, **kw) -> dict:
        base = dict(retention_days_nas=90, retention_days_dropbox=7,
                    max_bytes_nas=1000, pre_padding=5, post_padding=5,
                    settle_delay=30, keep_snapshots=True, keep_clean_copies=False,
                    filter=FilterIn().model_dump())
        base.update(kw)
        return base

    def test_valores_validos(self):
        c = ConfigIn(**self.cuerpo())
        self.assertEqual(c.retention_days_nas, 90)

    def test_rechaza_retenciones_negativas(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            ConfigIn(**self.cuerpo(retention_days_nas=0))
        with self.assertRaises(ValidationError):
            ConfigIn(**self.cuerpo(pre_padding=-1))
        with self.assertRaises(ValidationError):
            ConfigIn(**self.cuerpo(max_bytes_nas=0))

    def test_la_regla_dropbox_menor_que_nas_es_del_proyecto(self):
        """El modelo la acepta; quien la impone es el endpoint, para poder
        explicar el motivo con las dos cifras delante."""
        c = ConfigIn(**self.cuerpo(retention_days_dropbox=90))
        self.assertGreaterEqual(c.retention_days_dropbox, c.retention_days_nas)

    def test_el_filtro_viaja_entero(self):
        f = FilterIn(exclude_cameras=["Exterior01", "Exterior02"], min_duration=5.0)
        vf = f.to_filter()
        self.assertEqual(vf.exclude_cameras, ["Exterior01", "Exterior02"])
        self.assertEqual(vf.min_duration, 5.0)
        self.assertFalse(vf.decide(camera="Exterior01", label="person", start=1.0)[0])

    def test_simular_tiene_valores_por_defecto_razonables(self):
        s = SimulateIn()
        self.assertTrue(s.keep_snapshots)
        self.assertFalse(s.keep_clean_copies)   # el webp casi dobla el coste de imagen
        self.assertTrue(s.filter.enabled)


if __name__ == "__main__":
    unittest.main()


class TestRutasRegistradas(unittest.TestCase):
    """Regresión: al reescribir el bloque de eventos se borraron sin querer los
    endpoints de media, que estaban entre medias del texto reemplazado. La app
    arrancaba perfectamente y las miniaturas devolvían 404 sin más pista."""

    def rutas(self) -> set:
        from frigatevault.api import app
        return {r.path for r in app.routes if hasattr(r, "path")}

    def test_estan_todos_los_endpoints_esperados(self):
        esperados = {
            "/healthz", "/api/auth", "/api/login", "/api/logout", "/api/password",
            "/api/status", "/api/metrics", "/api/metrics/series", "/api/metrics/cameras",
            "/api/forecast", "/api/simulate", "/api/report", "/api/alerts",
            "/api/events", "/api/events/counts", "/api/events/{event_id}",
            "/api/events/{event_id}/star", "/api/events/retry", "/api/cameras",
            "/api/media/{file_id}", "/api/media/{file_id}/download",
            "/api/thumb/{file_id}", "/api/thumbs/stats", "/api/starred/stats",
            "/api/config", "/api/purge", "/api/reconcile", "/api/browse",
            "/api/dropbox/status", "/api/dropbox/auth-url", "/api/dropbox/authorize",
            "/api/dropbox/forget", "/api/dropbox/retry", "/api/dropbox/upload-now",
            "/api/dropbox/purge", "/", "/icon.svg", "/favicon.ico",
        }
        faltan = esperados - self.rutas()
        self.assertEqual(faltan, set(), f"faltan endpoints: {sorted(faltan)}")

    def test_las_rutas_fijas_van_antes_que_las_variables(self):
        """FastAPI resuelve en orden: si `/api/events/{event_id}` se define
        antes, se traga `/api/events/retry` y `/api/events/counts` como si
        fueran identificadores."""
        from frigatevault.api import app
        orden = [r.path for r in app.routes if hasattr(r, "path")]
        variable = orden.index("/api/events/{event_id}")
        for fija in ("/api/events/counts", "/api/events/retry"):
            self.assertLess(orden.index(fija), variable,
                            f"{fija} se define después de la ruta con parámetro")
