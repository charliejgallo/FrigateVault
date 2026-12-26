"""Pruebas de la subida a Dropbox, con un cliente de mentira.

No tocan la red: lo que se comprueba es la política —qué se sube, qué no, y qué
pasa cuando Dropbox se queja—, que es donde están las decisiones.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

import httpx

from frigatevault import db as dbm
from frigatevault.cloud import CloudClient, CloudNetworkError, RateLimited
from frigatevault.dropbox import (DropboxAuthError, DropboxClient, DropboxError,
                                  DropboxNetworkError, Tokens,
                                  TokenStore, authorize_url, pkce_pair)
from frigatevault.cloud_sync import CloudSync

DIA = 86400.0


class ClienteFalso(CloudClient):
    """Imita lo justo de DropboxClient para probar la política."""

    def __init__(self, *, configured=True, fallo=None):
        self.tokens = Tokens(app_key="k", refresh_token="r", account="alguien")
        self.configured = configured
        self.subidos: list[tuple[str, str]] = []
        self.borrados: list[str] = []
        self.fallo = fallo          # excepción a lanzar en upload

    def upload(self, local, remote):
        if self.fallo:
            raise self.fallo
        self.subidos.append((local, remote))
        return {"path_display": remote}

    kind, BUSY = "dropbox", DropboxClient.BUSY

    def delete_batch(self, paths):
        self.borrados += paths
        return ["" for _ in paths]

    def delete_start(self, paths):
        return "", self.delete_batch(paths)

    def space_usage(self):
        return {"used": 1000, "allocated": 2000}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.archive = os.path.join(self.dir, "archive")
        os.makedirs(self.archive)
        self.store = dbm.Store(os.path.join(self.dir, "t.db"))
        self.store.BACKOFF_FILE = 0.0      # sin esperar entre reintentos
        self.ahora = 1789000000.0
        self.store.add_event("e1", "Timbre", "person", self.ahora, self.ahora + 20,
                             selected=True, reason="acepta", source="test")

    def tearDown(self):
        self.store.close()

    def archivar(self, rel, *, edad_dias=0.5, size=100):
        full = os.path.join(self.archive, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(b"x" * size)
        self.store.add_file("e1", "video", rel, self.ahora - edad_dias * DIA, size=size)
        return full

    def sync(self, cliente=None, *, dias=7):
        return CloudSync(self.store, cliente or ClienteFalso(),
                           archive_dir=self.archive, retention_days=dias)


class TestPKCE(unittest.TestCase):
    def test_par_valido(self):
        v, c = pkce_pair()
        self.assertGreaterEqual(len(v), 43)
        self.assertNotEqual(v, c)
        for x in (v, c):
            self.assertNotIn("=", x)     # base64url sin relleno

    def test_cada_par_es_distinto(self):
        self.assertNotEqual(pkce_pair()[0], pkce_pair()[0])

    def test_la_url_pide_acceso_permanente(self):
        """Sin `offline` no hay refresh token, y el acceso muere a las 4 horas."""
        u = authorize_url("MICLAVE", "reto")
        self.assertIn("token_access_type=offline", u)
        self.assertIn("code_challenge_method=S256", u)
        self.assertIn("client_id=MICLAVE", u)
        self.assertNotIn("client_secret", u)

    def test_los_tokens_no_se_imprimen(self):
        t = Tokens(app_key="k", refresh_token="SECRETO", access_token="TAMBIEN")
        self.assertNotIn("SECRETO", repr(t))
        self.assertNotIn("TAMBIEN", repr(t))


class TestSubida(Base):
    def test_sube_lo_pendiente(self):
        self.archivar("Timbre/a.mp4")
        c = ClienteFalso()
        r = self.sync(c).upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 1)
        self.assertEqual(c.subidos[0][1], "/FrigateVault/Timbre/a.mp4")

    def test_no_repite_lo_ya_subido(self):
        self.archivar("Timbre/a.mp4")
        c = ClienteFalso()
        s = self.sync(c)
        s.upload_batch(now=self.ahora)
        s.upload_batch(now=self.ahora)
        self.assertEqual(len(c.subidos), 1)

    def test_no_sube_lo_que_ya_venceria(self):
        """Subir para borrarlo en el ciclo siguiente solo gasta la subida."""
        self.archivar("Timbre/viejo.mp4", edad_dias=30)
        c = ClienteFalso()
        r = self.sync(c, dias=7).upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 0)
        self.assertEqual(r.skipped, 1)
        self.assertEqual(c.subidos, [])

    def test_sube_primero_lo_mas_reciente(self):
        """Con atasco, lo que urge resguardar es lo que acaba de pasar."""
        for nombre, edad in (("viejo", 5), ("medio", 2), ("nuevo", 0.01)):
            self.archivar(f"Timbre/{nombre}.mp4", edad_dias=edad)
        c = ClienteFalso()
        s = self.sync(c)
        s.workers = 1          # con un hilo el orden de llegada es el de la cola
        for _ in range(3):
            s.upload_batch(limit=1, now=self.ahora)
        self.assertEqual([r.rsplit("/", 1)[1] for _, r in c.subidos],
                         ["nuevo.mp4", "medio.mp4", "viejo.mp4"])

    def test_la_tanda_toma_los_mas_recientes(self):
        for i in range(10):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=i * 0.5)
        filas = self.store.files_pending_upload(limit=3)
        self.assertEqual([f.rel_path for f in filas],
                         ["Timbre/0.mp4", "Timbre/1.mp4", "Timbre/2.mp4"])

    def test_no_sube_lo_que_ya_no_esta_en_el_nas(self):
        f = self.archivar("Timbre/a.mp4")
        os.remove(f)
        r = self.sync().upload_batch(now=self.ahora)
        self.assertEqual(r.skipped, 1)

    def test_sin_autorizar_no_hace_nada(self):
        self.archivar("Timbre/a.mp4")
        c = ClienteFalso(configured=False)
        r = self.sync(c).upload_batch()
        self.assertEqual(r.uploaded, 0)
        self.assertEqual(c.subidos, [])

    def test_un_fallo_no_bloquea_la_cola(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        self.archivar("Timbre/b.mp4", edad_dias=0.2)
        c = ClienteFalso(fallo=DropboxError("500 interno"))
        r = self.sync(c).upload_batch(now=self.ahora)
        self.assertEqual(r.failed, 2)      # ambos lo intentaron
        self.assertEqual(r.uploaded, 0)

    def test_los_atascados_salen_de_la_cola(self):
        """Reintentar en bucle un fichero imposible bloquea todo lo de detrás."""
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=DropboxError("no hay manera"))
        s = self.sync(c)
        for _ in range(6):
            s.upload_batch(now=self.ahora)
        pend, atascados = self.store.count_pending_upload()
        self.assertEqual(pend, 0)
        self.assertEqual(atascados, 1)

    def test_reintentar_los_atascados(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        malo = ClienteFalso(fallo=DropboxError("temporal"))
        s = self.sync(malo)
        for _ in range(6):
            s.upload_batch(now=self.ahora)
        self.assertEqual(self.store.retry_failures(dest="dropbox"), 1)
        bueno = ClienteFalso()
        s2 = self.sync(bueno)
        r = s2.upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 1)

    def test_el_limite_de_ritmo_para_la_tanda_entera(self):
        """Si Dropbox pide esperar, insistir con el siguiente empeora las cosas."""
        for i in range(4):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=RateLimited(120))
        s = self.sync(c)
        r = s.upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 0)
        self.assertEqual(r.failed, 0)          # no cuenta como fallo del fichero
        self.assertGreater(s.paused_until, 0)
        # Y mientras dure la pausa, ni se intenta.
        c2 = ClienteFalso()
        s.client = c2
        s.upload_batch(now=self.ahora)
        self.assertEqual(c2.subidos, [])

    def test_perder_la_autorizacion_para_la_tanda(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        self.archivar("Timbre/b.mp4", edad_dias=0.2)
        c = ClienteFalso(fallo=DropboxAuthError("hay que reautorizar"))
        r = self.sync(c).upload_batch(now=self.ahora)
        self.assertEqual(r.failed, 0)
        self.assertEqual(r.uploaded, 0)


class TestRetencionDropbox(Base):
    def subir(self, rel, edad_dias):
        self.archivar(rel, edad_dias=edad_dias)
        fila = [f for f in self.store.files_by_age() if f.rel_path == rel][0]
        self.store.mark_uploaded(fila.id, f"/FrigateVault/{rel}")
        return fila

    def test_borra_lo_vencido(self):
        self.subir("Timbre/viejo.mp4", 30)
        self.subir("Timbre/nuevo.mp4", 1)
        c = ClienteFalso()
        r = self.sync(c, dias=7).purge(dry_run=False, now=self.ahora)
        self.assertEqual(r.deleted, 1)
        self.assertEqual(c.borrados, ["/FrigateVault/Timbre/viejo.mp4"])

    def test_la_simulacion_no_borra(self):
        self.subir("Timbre/viejo.mp4", 30)
        c = ClienteFalso()
        r = self.sync(c, dias=7).purge(dry_run=True, now=self.ahora)
        self.assertEqual(r.deleted, 1)
        self.assertEqual(c.borrados, [])

    def test_purgar_dropbox_no_toca_el_nas(self):
        """Dropbox retiene menos: al vencer allí, el fichero sigue en el NAS."""
        f = self.subir("Timbre/viejo.mp4", 30)
        ruta = os.path.join(self.archive, "Timbre/viejo.mp4")
        self.sync(dias=7).purge(dry_run=False, now=self.ahora)
        self.assertTrue(os.path.exists(ruta))
        self.assertEqual(self.store.totals()["files"], 1)

    def test_usa_la_ruta_remota_registrada(self):
        f = self.subir("Timbre/a.mp4", 30)
        self.store.mark_uploaded(f.id, "/otra/ruta/rara.mp4")
        c = ClienteFalso()
        self.sync(c, dias=7).purge(dry_run=False, now=self.ahora)
        self.assertEqual(c.borrados, ["/otra/ruta/rara.mp4"])

    def test_por_partes_dice_si_queda_mas(self):
        """Con mucho atraso se borra por partes, para subir algo entre medias."""
        for i in range(5):
            self.subir(f"Timbre/v{i}.mp4", 30 - i)
        c = ClienteFalso()
        s = self.sync(c, dias=7)
        r = [s.purge_step(now=self.ahora, limit=2) for _ in range(3)]
        self.assertEqual([(x.deleted, x.more) for x in r],
                         [(2, True), (2, True), (1, False)])
        self.assertEqual(c.borrados[0], "/FrigateVault/Timbre/v0.mp4")

    def test_lo_que_dropbox_no_borra_sigue_constando(self):
        self.subir("Timbre/a.mp4", 30)
        self.subir("Timbre/b.mp4", 29)

        class Terco(ClienteFalso):
            def delete_batch(self, paths):
                return ["no se deja" if "a.mp4" in p else "" for p in paths]

        r = self.sync(Terco(), dias=7).purge_step(now=self.ahora, limit=2)
        self.assertEqual((r.deleted, len(r.errors)), (1, 1))
        self.assertEqual(self.store.cloud_totals()["files"], 1)

        class Pared(ClienteFalso):
            def delete_batch(self, paths):
                return ["no se deja" for _ in paths]

        class Calma(ClienteFalso):
            def delete_batch(self, paths):
                raise RateLimited(5)

        r = self.sync(Calma(), dias=7).purge_step(now=self.ahora, limit=1)
        self.assertTrue(r.running, "tras la pausa hay que seguir, no esperar una hora")

        r = self.sync(Pared(), dias=7).purge_step(now=self.ahora, limit=1)
        self.assertFalse(r.more, "sin avance no hay que insistir")

    def test_no_espera_a_que_dropbox_termine(self):
        """Dropbox tarda minutos por lote; mientras tanto hay que poder subir."""
        for i in range(3):
            self.subir(f"Timbre/v{i}.mp4", 30 - i)

        class Lento(ClienteFalso):
            pasos = [None, DropboxNetworkError("corte"), RateLimited(5), ["", "no se deja"], [""]]
            pedidos = 0

            def delete_start(self, paths):
                Lento.pedidos += 1
                return "j", None

            def delete_check(self, job, n):
                x = self.pasos.pop(0)
                if isinstance(x, Exception):
                    raise x
                return x

        s = self.sync(Lento(), dias=7)
        paso = lambda: s.purge_step(now=self.ahora, limit=2)
        for _ in range(4):          # pedido, en curso, corte de red, pausa
            r = paso()
            self.assertEqual((r.deleted, r.running, r.more), (0, True, False))
        self.assertEqual(Lento.pedidos, 1, "el lote en curso no se vuelve a pedir")
        self.assertEqual(self.store.cloud_totals()["files"], 3)
        r = paso()
        self.assertEqual((r.deleted, r.running, r.more, len(r.errors)), (1, False, True, 1))
        self.assertEqual(self.store.cloud_totals()["files"], 2)

    def test_si_dropbox_no_da_abasto_se_repite_pronto(self):
        """Subir mientras borra hace que rechace ficheros o el lote entero. No es
        un error: ni aviso, ni una hora de espera, ni bajar el ritmo."""
        self.subir("Timbre/a.mp4", 30)
        self.subir("Timbre/b.mp4", 29)

        class Agobiado(ClienteFalso):
            def delete_start(self, paths):
                return "j", None

            def delete_check(self, job, n):
                raise DropboxError("{'.tag': 'failed', 'too_many_write_operations'}")

        s = self.sync(Agobiado(), dias=7)
        s.purge_step(now=self.ahora)
        w = s.workers
        for i in range(9):
            s._bajar_ritmo(now=self.ahora + i)
        self.assertEqual(s.workers, w)
        r = s.purge_step(now=self.ahora)
        self.assertEqual((r.busy, r.running, r.errors), (True, False, []))

        s.client.delete_start = lambda p: ("", ["", '{"too_many_write_operations"}'])
        r = s.purge_step(now=self.ahora)
        self.assertEqual((r.deleted, r.busy, r.errors), (1, True, []))
        self.assertEqual(self.store.cloud_totals()["files"], 1)

    def test_un_lote_eterno_se_suelta(self):
        self.subir("Timbre/a.mp4", 30)

        class Eterno(ClienteFalso):
            def delete_start(self, paths):
                return "j", None

            def delete_check(self, job, n):
                return None

        s = self.sync(Eterno(), dias=7)
        s.purge_step(now=self.ahora)
        s.PLAZO_BORRADO = -1
        r = s.purge_step(now=self.ahora)
        self.assertEqual((r.running, len(r.errors)), (False, 1))
        self.assertTrue(s.purge_step(now=self.ahora).running, "después se vuelve a pedir")


class TestEstado(Base):
    def test_informa_de_la_cola(self):
        self.archivar("Timbre/a.mp4")
        s = self.sync().status()
        self.assertTrue(s["configured"])
        self.assertEqual(s["pending"], 1)
        self.assertEqual(s["files"], 0)

    def test_sin_configurar_lo_dice(self):
        s = self.sync(ClienteFalso(configured=False)).status()
        self.assertFalse(s["configured"])
        self.assertNotIn("space", s)


if __name__ == "__main__":
    unittest.main()


class TestPermisosDeLaApp(Base):
    """Un permiso que falta en la app no es un fallo del fichero.

    Reintentar no lo arregla: hasta que alguien lo marque en Dropbox y
    reautorice, todas las subidas fallan igual. Si se contara como fallo del
    fichero, la cola entera acabaría marcada como atascada por un problema de
    configuración.
    """

    def test_no_gasta_los_reintentos_de_la_cola(self):
        for i in range(3):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=DropboxAuthError("falta el permiso 'files.content.write'"))
        s = self.sync(c)
        for _ in range(6):
            s.upload_batch(now=self.ahora)
        pend, atascados = self.store.count_pending_upload()
        self.assertEqual(atascados, 0, "marcó como atascados ficheros que estaban bien")
        self.assertEqual(pend, 3)

    def test_el_estado_pide_reautorizar(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=DropboxAuthError("falta el permiso"))
        s = self.sync(c)
        s.upload_batch(now=self.ahora)
        self.assertTrue(s.status()["needs_authorization"])

    def test_al_arreglarlo_sube_sin_intervencion(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        s = self.sync(ClienteFalso(fallo=DropboxAuthError("falta el permiso")))
        s.upload_batch(now=self.ahora)
        bueno = ClienteFalso()
        s.client = bueno
        r = s.upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 1)
        self.assertFalse(s.status()["needs_authorization"])


class TestTendenciaDeLaCola(Base):
    """Si la cola crece sin parar, lo de hoy no estará fuera de casa nunca.
    Es la métrica que decide si esta copia sirve de algo."""

    def test_sin_historial_no_inventa(self):
        s = self.sync()
        self.assertFalse(s.trend(100, 0, now=1000)["known"])

    def test_detecta_que_se_vacia(self):
        s = self.sync()
        s.trend(1000, 0, now=0)
        t = s.trend(700, 300, now=600)      # diez minutos después
        self.assertTrue(t["draining"])
        self.assertEqual(t["uploads_per_min"], 30.0)
        self.assertGreater(t["minutes_to_empty"], 0)

    def test_avisa_si_crece(self):
        s = self.sync()
        s.trend(100, 0, now=0)
        t = s.trend(400, 50, now=600)
        self.assertFalse(t["draining"])
        self.assertIn("crece", t["warning"])

    def test_una_cola_estable_no_alarma(self):
        s = self.sync()
        s.trend(500, 0, now=0)
        t = s.trend(500, 60, now=600)
        self.assertIsNone(t["draining"])
        self.assertNotIn("warning", t)

    def test_olvida_lo_viejo(self):
        """Media móvil de un cuarto de hora: sin eso, una tanda suelta de hace
        una hora seguiría pesando en la tendencia de ahora."""
        s = self.sync()
        s.trend(1000, 0, now=0)
        s.trend(900, 100, now=1800)        # media hora después
        self.assertLessEqual(len(s._muestras), 2)
        self.assertGreaterEqual(s._muestras[0][0], 900)


class TestSubidaEnParalelo(Base):
    """Subir de uno en uno desaprovecha la conexión: cada fichero gasta latencia
    y negociación TLS sin transferir nada. Lo que se prueba aquí es que
    paralelizar no rompe las garantías que ya había."""

    def test_sube_varios_a_la_vez(self):
        import threading
        simultaneos, pico = [0], [0]
        lock = threading.Lock()

        class Lento(ClienteFalso):
            def upload(self, local, remote):
                with lock:
                    simultaneos[0] += 1
                    pico[0] = max(pico[0], simultaneos[0])
                import time as _t
                _t.sleep(0.05)
                with lock:
                    simultaneos[0] -= 1
                return super().upload(local, remote)

        for i in range(8):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = Lento()
        s = CloudSync(self.store, c, archive_dir=self.archive,
                        retention_days=7, workers=4)
        r = s.upload_batch(limit=8, now=self.ahora)
        self.assertEqual(r.uploaded, 8)
        self.assertGreater(pico[0], 1, "subió de uno en uno")
        self.assertLessEqual(pico[0], 4, "se pasó del número de hilos pedido")

    def test_los_resultados_se_cuentan_bien_con_varios_hilos(self):
        for i in range(10):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1, size=100)
        c = ClienteFalso()
        s = CloudSync(self.store, c, archive_dir=self.archive,
                        retention_days=7, workers=4)
        r = s.upload_batch(limit=10, now=self.ahora)
        self.assertEqual(r.uploaded, 10)
        self.assertEqual(r.bytes, 1000)
        self.assertEqual(len(c.subidos), 10)
        pend, _ = self.store.count_pending_upload()
        self.assertEqual(pend, 0)

    def test_el_limite_de_ritmo_para_a_todos(self):
        """Si Dropbox pide calma, insistir con los demás hilos empeora."""
        for i in range(8):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=RateLimited(120))
        s = CloudSync(self.store, c, archive_dir=self.archive,
                        retention_days=7, workers=4)
        r = s.upload_batch(limit=8, now=self.ahora)
        self.assertEqual(r.uploaded, 0)
        self.assertEqual(r.failed, 0)
        self.assertGreater(s.paused_until, 0)

    def test_sigue_sin_subir_lo_ya_vencido(self):
        self.archivar("Timbre/viejo.mp4", edad_dias=30)
        self.archivar("Timbre/nuevo.mp4", edad_dias=0.1)
        c = ClienteFalso()
        s = CloudSync(self.store, c, archive_dir=self.archive,
                        retention_days=7, workers=4)
        r = s.upload_batch(limit=10, now=self.ahora)
        self.assertEqual(r.uploaded, 1)
        self.assertEqual(r.skipped, 1)

    def test_con_un_solo_hilo_se_comporta_igual(self):
        for i in range(4):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = ClienteFalso()
        s = CloudSync(self.store, c, archive_dir=self.archive,
                        retention_days=7, workers=1)
        self.assertEqual(s.upload_batch(limit=4, now=self.ahora).uploaded, 4)


class TestRitmoAdaptativo(Base):
    """El límite de Dropbox va por volumen en el tiempo, no por cuántas
    conexiones abras. Restar un hilo por cada queja hundió el ritmo de ocho a
    uno en dos minutos sin arreglar nada, y allí se quedó atascado. Se reacciona
    a que las quejas sean **frecuentes**."""

    def sync8(self, cliente):
        return CloudSync(self.store, cliente, archive_dir=self.archive,
                           retention_days=7, workers=8)

    def test_una_queja_suelta_no_baja_el_ritmo(self):
        s = self.sync8(ClienteFalso())
        s._bajar_ritmo(now=1000)
        self.assertEqual(s.workers, 8)

    def test_dos_quejas_tampoco(self):
        s = self.sync8(ClienteFalso())
        s._bajar_ritmo(now=1000)
        s._bajar_ritmo(now=1060)
        self.assertEqual(s.workers, 8)

    def test_tres_quejas_seguidas_si(self):
        s = self.sync8(ClienteFalso())
        for t in (1000, 1060, 1120):
            s._bajar_ritmo(now=t)
        self.assertEqual(s.workers, 7)

    def test_quejas_espaciadas_no_cuentan(self):
        """Tres quejas en una hora es Dropbox respirando, no una señal."""
        s = self.sync8(ClienteFalso())
        for t in (1000, 2000, 3000):
            s._bajar_ritmo(now=t)
        self.assertEqual(s.workers, 8)

    def test_no_baja_dos_veces_seguidas_sin_dar_margen(self):
        """Hay que dejar ver si el ajuste anterior sirvió de algo."""
        s = self.sync8(ClienteFalso())
        for t in (1000, 1060, 1120):
            s._bajar_ritmo(now=t)
        self.assertEqual(s.workers, 7)
        for t in (1130, 1140, 1150):
            s._bajar_ritmo(now=t)
        self.assertEqual(s.workers, 7)

    def test_nunca_se_hunde_hasta_uno(self):
        """Con un solo hilo el ritmo se desploma; y como bajar no evita el 429,
        hundirse no arregla nada."""
        s = self.sync8(ClienteFalso())
        t = 1000
        for _ in range(60):
            t += 400
            for _ in range(3):
                t += 30
                s._bajar_ritmo(now=t)
        self.assertGreaterEqual(s.workers, s.MIN_WORKERS)

    def test_sube_tras_un_rato_largo_sin_quejas(self):
        s = self.sync8(ClienteFalso())
        s.workers = 4
        s._subir_ritmo(now=1000)
        self.assertEqual(s.workers, 5)

    def test_no_sube_si_hubo_quejas_recientes(self):
        s = self.sync8(ClienteFalso())
        s.workers = 4
        s._bajar_ritmo(now=1000)
        s._subir_ritmo(now=1100)
        self.assertEqual(s.workers, 4)

    def test_no_sube_dos_veces_seguidas(self):
        s = self.sync8(ClienteFalso())
        s.workers = 4
        s._subir_ritmo(now=1000)
        s._subir_ritmo(now=1100)
        self.assertEqual(s.workers, 5)

    def test_se_recupera_tras_una_mala_racha(self):
        """Lo que faltaba antes: poder volver arriba cuando escampa."""
        s = self.sync8(ClienteFalso())
        t = 1000
        for _ in range(3):
            for _ in range(3):
                t += 30
                s._bajar_ritmo(now=t)
            t += 400
        bajo = s.workers
        self.assertLess(bajo, 8)
        for _ in range(3):
            t += 500
            s._subir_ritmo(now=t)
        self.assertGreater(s.workers, bajo)

    def test_el_estado_lo_muestra(self):
        s = self.sync8(ClienteFalso())
        st = s.status()
        self.assertEqual(st["max_workers"], 8)
        self.assertIn("workers", st)


class TestRitmoRecordado(Base):
    """Lo aprendido debe sobrevivir a un reinicio: si ayer se descubrió que
    Dropbox aguanta seis, volver a averiguarlo desde cero —y a base de 429—
    cada vez que arranca el contenedor es tirar el trabajo hecho."""

    def sync(self, cliente=None, *, workers=8):
        return CloudSync(self.store, cliente or ClienteFalso(),
                           archive_dir=self.archive, retention_days=7,
                           workers=workers)

    def test_sin_nada_aprendido_empieza_por_el_techo(self):
        """Siempre se intenta lo máximo: solo se baja si hay motivo."""
        self.assertEqual(self.sync(workers=8).workers, 8)

    def test_lo_aprendido_se_guarda(self):
        s = self.sync()
        for t in (1000, 1060, 1120):
            s._bajar_ritmo(now=t)
        self.assertEqual(self.store.get_state("dropbox_workers"), "7")

    def test_al_arrancar_se_recupera(self):
        self.store.set_state("dropbox_workers", "3")
        self.assertEqual(self.sync(workers=8).workers, 3)

    def test_no_se_pasa_del_techo_si_este_baja(self):
        """Alguien puede bajar el techo en la configuración después."""
        self.store.set_state("dropbox_workers", "8")
        self.assertEqual(self.sync(workers=4).workers, 4)

    def test_un_valor_corrupto_no_rompe_el_arranque(self):
        for basura in ("", "cero", "-3", "0"):
            self.store.set_state("dropbox_workers", basura)
            self.assertEqual(self.sync(workers=6).workers, 6)

    def test_tambien_se_guarda_al_subir(self):
        self.store.set_state("dropbox_workers", "2")
        s = self.sync()
        s._subir_ritmo(now=10_000)
        self.assertEqual(s.workers, 3)
        self.assertEqual(self.store.get_state("dropbox_workers"), "3")

    def test_el_ciclo_completo_converge(self):
        """Baja cuando las quejas se acumulan, y al reiniciar arranca donde lo
        dejó en vez de volver a chocar desde el techo."""
        s = self.sync()
        for t in (1000, 1060, 1120):
            s._bajar_ritmo(now=t)
        self.assertEqual(s.workers, 7)
        self.assertEqual(self.store.get_state("dropbox_workers"), "7")
        self.assertEqual(self.sync().workers, 7)

    def test_el_suelo_tambien_se_respeta_al_recordar(self):
        self.store.set_state("dropbox_workers", "1")
        self.assertGreaterEqual(self.sync().workers, CloudSync.MIN_WORKERS)


class TestEstadoSinRed(Base):
    """Un chequeo de salud que depende de un servicio de fuera no mide si
    estamos vivos: mide si Dropbox contesta. Con la conexión ocupada subiendo,
    esa consulta tardaba quince segundos y el servicio entero parecía colgado."""

    class ClienteQueCuenta(ClienteFalso):
        def __init__(self):
            super().__init__()
            self.consultas = 0

        def space_usage(self):
            self.consultas += 1
            return {"used": 1000, "allocated": 2000}

    def test_el_modo_rapido_no_toca_la_red(self):
        c = self.ClienteQueCuenta()
        s = self.sync(c)
        s.status(fast=True)
        self.assertEqual(c.consultas, 0)
        self.assertNotIn("space", s.status(fast=True))

    def test_el_modo_normal_si_consulta(self):
        c = self.ClienteQueCuenta()
        s = self.sync(c)
        st = s.status()
        self.assertEqual(c.consultas, 1)
        self.assertIn("space", st)

    def test_el_modo_rapido_sigue_dando_lo_importante(self):
        """Debe servir para saber si hay atasco, que es para lo que se mira."""
        self.archivar("Timbre/a.mp4")
        st = self.sync(self.ClienteQueCuenta()).status(fast=True)
        self.assertEqual(st["pending"], 1)
        self.assertIn("configured", st)
        self.assertIn("workers", st)


class TestCortesDeRed(Base):
    """Un `WriteTimeout` suelto abortaba la tanda entera con un traceback —14
    veces en cuatro días—. Un corte es cosa de la red, no del fichero."""

    CORTE = "sin conexión con Dropbox (WriteTimeout)"

    def test_un_corte_no_gasta_los_reintentos(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        s = self.sync(ClienteFalso(fallo=DropboxNetworkError(self.CORTE)))
        for _ in range(8):          # más que los cinco intentos de un fichero
            s.paused_until = 0
            r = s.upload_batch(now=self.ahora)
            self.assertEqual(r.failed, 0)
            self.assertEqual(r.network_errors, 1)
        self.assertEqual(self.store.count_pending_upload(), (1, 0))

    def test_para_la_tanda_espera_y_luego_sigue(self):
        for i in range(4):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        c = ClienteFalso(fallo=DropboxNetworkError(self.CORTE))
        s = self.sync(c)
        r = s.upload_batch(now=self.ahora)
        self.assertEqual(r.uploaded, 0)
        self.assertGreater(r.paused_until, time.time() + 30)
        self.assertIn("sin conexión", s.last_error)
        c.fallo = None                      # vuelve la red
        self.assertEqual(s.upload_batch(now=self.ahora).uploaded, 0)   # aún en pausa
        s.paused_until = 0
        self.assertEqual(s.upload_batch(now=self.ahora).uploaded, 4)
        self.assertEqual(s.last_error, "")

    def test_varios_hilos_caidos_a_la_vez_son_una_sola_queja(self):
        for i in range(8):
            self.archivar(f"Timbre/{i}.mp4", edad_dias=0.1)
        s = CloudSync(self.store, ClienteFalso(fallo=DropboxNetworkError(self.CORTE)),
                        archive_dir=self.archive, retention_days=7, workers=8)
        r = s.upload_batch(limit=8, now=self.ahora)
        self.assertGreaterEqual(r.network_errors, 1)
        self.assertEqual(len(s._quejas), 1)
        self.assertEqual(s.workers, 8)

    def test_cortes_repetidos_bajan_el_ritmo(self):
        self.archivar("Timbre/a.mp4", edad_dias=0.1)
        s = CloudSync(self.store, ClienteFalso(fallo=DropboxNetworkError(self.CORTE)),
                        archive_dir=self.archive, retention_days=7, workers=8)
        for _ in range(3):
            s.paused_until = 0
            s.upload_batch(now=self.ahora)
        self.assertEqual(s.workers, 7)

    def test_la_purga_se_detiene_sin_red(self):
        """Sin red, insistir con los demás lotes solo encadena esperas."""
        for i in range(5):
            self.archivar(f"Timbre/v{i}.mp4", edad_dias=30)
        for f in self.store.files_by_age():
            self.store.mark_uploaded(f.id, f"/FrigateVault/{f.rel_path}")

        class SinRed(ClienteFalso):
            MAX_LOTE = 1
            intentos = 0

            def delete_batch(self, paths):
                SinRed.intentos += 1
                raise DropboxNetworkError("sin conexión con Dropbox (ConnectError)")

        r = self.sync(SinRed(), dias=7).purge(dry_run=False, now=self.ahora)
        self.assertEqual(SinRed.intentos, 1)
        self.assertEqual(r.deleted, 0)
        self.assertEqual(len(r.errors), 1)


class TestClienteSinRed(unittest.TestCase):
    """El cliente de verdad, con la red simulada por httpx."""

    def cliente(self, handler, **tok):
        d = tempfile.mkdtemp()
        store = TokenStore(os.path.join(d, "tokens.json"))
        store.save(Tokens(app_key="k", refresh_token="r", **tok))
        c = DropboxClient(store)
        c._client = httpx.Client(transport=httpx.MockTransport(handler))
        f = os.path.join(d, "a.mp4")
        with open(f, "wb") as fh:
            fh.write(b"x" * 10)
        return c, f

    def borrar(self, *respuestas, n=2, **kw):
        cola = list(respuestas)
        c, _ = self.cliente(lambda req: httpx.Response(200, json=cola.pop(0)),
                            access_token="a", expires_at=time.time() + 3600)
        with mock.patch("frigatevault.dropbox.time.sleep"):
            return c.delete_batch([f"/{i}.mp4" for i in range(n)], **kw)

    def test_el_borrado_por_lotes_espera_a_que_acabe(self):
        r = self.borrar({".tag": "async_job_id", "async_job_id": "j"},
                        {".tag": "in_progress"},
                        {".tag": "complete", "entries": [
                            {".tag": "success", "metadata": {}},
                            {".tag": "failure", "failure": {
                                ".tag": "path_lookup", "path_lookup": {".tag": "not_found"}}},
                            {".tag": "failure", "failure": {
                                ".tag": "too_many_write_operations"}}]}, n=3)
        self.assertEqual(r[:2], ["", ""], "que ya no esté es lo que se buscaba")
        self.assertIn("too_many_write_operations", r[2])

    def test_un_lote_fallido_no_se_da_por_borrado(self):
        for mala in ({".tag": "failed", "failed": {".tag": "too_many_write_operations"}},
                     {".tag": "complete", "entries": [{".tag": "success"}]}):
            with self.subTest(mala), self.assertRaises(DropboxError):
                self.borrar(mala)

    def test_un_lote_que_no_acaba_se_deja_para_luego(self):
        with self.assertRaises(CloudNetworkError):
            self.borrar({".tag": "async_job_id", "async_job_id": "j"}, timeout=-1)

    def test_un_timeout_al_subir_es_error_de_red(self):
        def handler(req):
            raise httpx.WriteTimeout("timed out", request=req)
        c, f = self.cliente(handler, access_token="a", expires_at=time.time() + 3600)
        with self.assertRaises(DropboxNetworkError):
            c.upload(f, "/FrigateVault/a.mp4")

    def test_sin_red_al_renovar_no_parece_falta_de_autorizacion(self):
        """Pedir reautorizar por un corte de red mandaría a arreglar lo que no
        está roto."""
        def handler(req):
            raise httpx.ConnectError("no route to host", request=req)
        c, f = self.cliente(handler)        # sin token de acceso: obliga a renovar
        with self.assertRaises(DropboxNetworkError) as cm:
            c.upload(f, "/FrigateVault/a.mp4")
        self.assertNotIsInstance(cm.exception, DropboxAuthError)

    def test_las_respuestas_de_dropbox_siguen_igual(self):
        def handler(req):
            return httpx.Response(429, headers={"Retry-After": "7"})
        c, f = self.cliente(handler, access_token="a", expires_at=time.time() + 3600)
        with self.assertRaises(RateLimited):
            c.upload(f, "/FrigateVault/a.mp4")
