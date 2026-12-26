"""Vídeos que no se pudieron sincronizar, y cuándo eso es un problema.

El caso que lo motivó: el 14 de octubre el servidor de Frigate se apagó y un solo
vídeo quedó sin archivar. El sensor marcó «problema» durante más de dos meses y
tapó dos caídas de verdad, de 63 y 42 horas.

Aquí va el servicio entero —base de datos, archivado, ffmpeg y API—; solo son de
mentira el share, que es una carpeta, y Dropbox.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from fastapi.testclient import TestClient

from frigatevault import api
from frigatevault.cloud import CloudClient
from frigatevault.config import Config
from frigatevault.dropbox import (DropboxAuthError, DropboxError, DropboxFull,
                                  DropboxNetworkError, Tokens)
from frigatevault.filters import VideoFilter
from frigatevault.health import Thresholds, evaluate
from frigatevault.monitor import Probe, QueueGrowth, check_archive
from frigatevault.mqtt import Event, EventListener, MqttConfig
from frigatevault.pipeline import Settings
from frigatevault.service import Service
from frigatevault.smb import SmbClient, SmbConfig, SmbError, SmbNotFound, SmbUnavailable

HORA = 3600.0


class ShareFalso:
    """El share de Frigate, servido desde una carpeta."""

    def __init__(self, raiz):
        self.raiz, self.caido, self.connect_pending = raiz, False, False
        self.rechaza: set[str] = set()      # cámaras cuyos ficheros dan error

    def _ruta(self, p):
        if self.caido:
            raise SmbUnavailable("servidor apagado")
        return os.path.join(self.raiz, p)

    def connect(self):
        self._ruta("")

    def close(self):
        pass

    def ping(self, p=""):
        self._ruta(p)

    def listdir(self, p="", *, missing_ok=False):
        r = self._ruta(p)
        if not os.path.isdir(r):
            if missing_ok:
                return []
            raise SmbNotFound(p)
        return sorted(os.listdir(r))

    def download(self, remoto, local, **_):
        r = self._ruta(remoto)
        if any(f"/{c}/" in remoto for c in self.rechaza):
            raise SmbError("acceso denegado")
        if not os.path.exists(r):
            raise SmbNotFound(remoto)
        shutil.copyfile(r, local)
        return os.path.getsize(local)


class DropboxFalso(CloudClient):
    kind = "dropbox"
    configured = True

    def __init__(self):
        self.tokens = Tokens(app_key="k", refresh_token="r", account="alguien")
        self.fallos: dict[str, Exception] = {}   # por trozo del nombre; "" = todos
        self.subidos: list[str] = []

    def upload(self, local, remoto):
        for trozo, e in self.fallos.items():
            if trozo in remoto:
                raise e
        self.subidos.append(remoto)

    def delete_start(self, rutas):
        return "", ["" for _ in rutas]

    def space_usage(self):
        return {"used": 1, "allocated": 2}

    def close(self):
        pass


class Caso(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.muestra = os.path.join(tempfile.mkdtemp(), "s.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc=size=64x48:rate=5:duration=10", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", cls.muestra], check=True)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.share = os.path.join(self.dir, "share")
        self.archivo = os.path.join(self.dir, "archivo")
        os.makedirs(os.path.join(self.share, "frigate/recordings"))
        os.makedirs(self.archivo)
        # Dos horas atrás: la grabación ya está cerrada y dentro de retención.
        self.t0 = time.time() // 60 * 60 - 2 * HORA
        self.n = 0
        self.svc = self.servicio()

    def tearDown(self):
        api._state.pop("service", None)
        self.svc.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def servicio(self, **kw) -> Service:
        cfg = Config(
            smb=SmbConfig("h", "media", "u", "p"), mqtt=MqttConfig("h"),
            settings=Settings(archive_dir=self.archivo, pre_padding=0, post_padding=0,
                              settle_delay=0, keep_snapshots=False),
            video_filter=VideoFilter(), db_path=os.path.join(self.dir, "fv.db"),
            dropbox_tokens_path=os.path.join(self.dir, "tokens.json"), **kw)
        svc = Service(cfg)
        svc.smb = svc.pipeline.smb = ShareFalso(self.share)
        svc.dropbox = svc.cloud.client = DropboxFalso()
        svc.store.BACKOFF_EVENT = svc.store.BACKOFF_FILE = 0.0
        svc.started_at = time.time() - 10 * HORA
        svc.listener = mock.Mock(messages=1, events=1, last_message=time.time(),
                                 down_since=None, frigate_offline_since=None,
                                 rejected="")
        svc.listener.connected.is_set.return_value = True
        return svc

    def reiniciar(self):
        self.svc.store.close()
        self.svc = self.servicio()

    def grabar(self, camara="Timbre", *, segmentos=("ok", "ok")) -> Event:
        """Un evento de 20 s con sus segmentos en el share."""
        self.n += 1
        t = self.t0 + 60 * self.n
        for i, tipo in enumerate(segmentos):
            d = datetime.fromtimestamp(t + 10 * i, timezone.utc)
            carpeta = os.path.join(self.share, "frigate/recordings",
                                   d.strftime("%Y-%m-%d/%H"), camara)
            os.makedirs(carpeta, exist_ok=True)
            destino = os.path.join(carpeta, d.strftime("%M.%S.mp4"))
            if tipo == "ok":
                shutil.copyfile(self.muestra, destino)
            else:
                with open(destino, "wb") as f:
                    f.write(b"" if tipo == "vacío" else b"basura" * 100)
        return Event(f"{t:.1f}-ev{self.n}", camara, "person", t, t + 20, 0.9, False, True)

    def agotar(self, ev, veces=5):
        for i in range(veces):
            self.svc.pipeline.process(ev, retry=i > 0)

    def agotar_subidas(self, veces=5):
        for _ in range(veces):
            self.svc.cloud.paused_until = 0.0
            self.svc.cloud.upload_batch()

    def fallan(self, n):
        self.svc.smb.rechaza.add("Mala")
        for _ in range(n):
            self.agotar(self.grabar("Mala"))

    def envejecer(self, horas):
        self.svc.store.conn.execute("UPDATE failures SET first_at = first_at - ?",
                                    (horas * HORA,))

    @property
    def estado(self):
        return self.svc.tick()

    def assertEstado(self, estado, problema, *trozos):
        s = self.estado
        self.assertEqual((s["estado"], s["problema"]), (estado, problema), s["motivo"])
        for t in trozos:
            self.assertIn(t, s["motivo"])
        return s


class TestUnVideoRechazado(Caso):
    def test_hacia_dropbox(self):
        bueno, malo = self.grabar(), self.grabar("Patio")
        self.agotar(bueno, 1); self.agotar(malo, 1)
        self.svc.dropbox.fallos["Patio"] = DropboxError("nombre no admitido")
        self.agotar_subidas()

        self.assertEqual(len(self.svc.dropbox.subidos), 1, "trabó al otro vídeo")
        s = self.assertEstado("advertencia", "OFF", "1 vídeo", "Dropbox", "Patio")
        self.assertEqual(s["sin_sincronizar"], 1)

        f, = self.svc.store.list_failures()
        self.assertEqual((f["dest"], f["camera"], f["attempts"]), ("dropbox", "Patio", 5))
        self.assertEqual(f["event_time"], malo.start_time)
        self.assertIn("nombre no admitido", f["error"])
        self.assertTrue(f["name"].endswith(".mp4"))
        # Ni borrado ni dado por sincronizado, y no se insiste más.
        self.assertTrue(os.path.exists(os.path.join(self.archivo, f["name"])))
        self.assertEqual(self.svc.store.count_pending_upload(), (0, 1))
        self.assertEqual(self.svc.store.files_pending_upload(), [])

    def test_hacia_el_nas(self):
        self.agotar(self.grabar(), 1)
        self.fallan(1)
        self.assertEstado("advertencia", "OFF", "1 vídeo", "NAS", "Mala")
        f, = self.svc.store.list_failures()
        self.assertEqual((f["dest"], f["attempts"], f["name"]), ("nas", 5, ""))
        self.assertIn("acceso denegado", f["error"])
        self.assertEqual(self.svc.store.retryable_events(), [])

    def test_quitar_de_la_lista(self):
        """Solo lo revisado, sin darlo por sincronizado y sin que vuelva al reiniciar."""
        self.agotar(self.grabar(), 1)
        self.fallan(2)
        st = self.svc.store
        a, b = [f["id"] for f in st.list_failures()]
        self.assertEqual(st.dismiss_failures([a]), 0)          # sin revisar no se puede
        st.review_failures([a])
        self.assertEqual(st.dismiss_failures(), 1)
        self.assertEqual([f["id"] for f in st.list_failures()], [b])
        self.assertEqual(st.failure_stats()["total"], 1)
        fila = st.conn.execute("SELECT outcome,error,event_id FROM failures WHERE id=?",
                               (a,)).fetchone()
        self.assertEqual(fila["outcome"], "dismissed")
        self.assertIn("acceso denegado", fila["error"])
        self.assertIsNone(st.conn.execute(
            "SELECT processed_at FROM events WHERE event_id=?",
            (fila["event_id"],)).fetchone()["processed_at"])
        self.reiniciar()
        self.assertEqual([f["id"] for f in self.svc.store.list_failures()], [b])

    def test_antes_de_agotar_los_intentos_no_se_dice_nada(self):
        self.svc.smb.rechaza.add("Mala")
        self.agotar(self.grabar("Mala"), 4)
        self.assertEstado("ok", "OFF")

    def test_la_espera_entre_intentos_crece(self):
        self.svc.store.BACKOFF_EVENT = 100.0
        self.svc.smb.rechaza.add("Mala")
        ev = self.grabar("Mala")
        esperas = []
        for i in range(3):
            self.svc.pipeline.process(ev, retry=i > 0)
            r = self.svc.store.conn.execute("SELECT next_try_at FROM events").fetchone()
            esperas.append(round((r[0] - time.time()) / 100))
        self.assertEqual(esperas, [1, 2, 4])


class TestUmbrales(Caso):
    def test_varios_por_debajo(self):
        self.fallan(9)
        self.envejecer(30)               # ni seguidos ni de hoy
        self.assertEstado("advertencia", "OFF", "9 vídeos")

    def test_por_encima_del_total(self):
        self.fallan(10)
        self.envejecer(30)
        self.assertEstado("problema", "ON", "10 vídeos", "límite 10")

    def test_tres_seguidos(self):
        self.fallan(2)
        self.assertEstado("advertencia", "OFF")
        self.fallan(1)
        self.assertEstado("problema", "ON", "3 vídeos fallidos en 60 min")

    def test_el_uno_por_ciento_del_dia(self):
        base = {"uptime": HORA, "mqtt": {"connected": True}}
        def con(dia, eventos):
            return evaluate(base | {"failures": {"unreviewed": dia, "last_day": dia,
                                                 "events_last_day": eventos}}).state
        self.assertEqual(con(4, 300), "problema")
        self.assertEqual(con(4, 3000), "advertencia")
        self.assertEqual(con(2, 20), "advertencia", "dos vídeos no llegan al mínimo")

    def test_son_configurables(self):
        self.svc.cfg.health = Thresholds(many=2, burst=50)
        self.fallan(2)
        self.assertEstado("problema", "ON", "límite 2")

    def test_el_video_y_la_imagen_de_un_evento_son_una_perdida(self):
        self.agotar(self.grabar(), 1)
        eid = self.svc.store.conn.execute("SELECT event_id FROM events").fetchone()[0]
        ruta = os.path.join(self.archivo, "img.webp")
        open(ruta, "wb").close()
        self.svc.store.add_file(eid, "snapshot", "img.webp", self.t0, size=1)
        self.svc.dropbox.fallos[""] = DropboxError("no")
        self.agotar_subidas()
        self.assertEqual(len(self.svc.store.list_failures()), 2)
        self.assertEqual(self.estado["sin_sincronizar"], 1)


class TestCaidas(Caso):
    def test_frigate_caido(self):
        """La avería del 14 de octubre, tal cual."""
        ev = self.grabar()
        self.svc.smb.caido = True
        self.agotar(ev, 12)
        r = self.svc.store.conn.execute("SELECT attempts, processed_at FROM events").fetchone()
        self.assertEqual(tuple(r), (0, None), "una caída gastó intentos del vídeo")

        self.svc.share_probe.run()
        self.assertEstado("ok", "OFF")                    # aún dentro del margen
        self.svc.share_probe.down_since -= 6 * 60
        self.assertEstado("problema", "ON", "carpeta de Frigate")

        # Vuelve sola, y el vídeo se recupera sin que nadie toque nada.
        self.svc.smb.caido = False
        self.svc.share_probe.run()
        self.agotar(ev, 1)
        self.svc.pipeline.process(ev, retry=True)
        self.assertEstado("ok", "OFF", "todo en orden")
        self.assertEqual(self.svc.store.totals()["files"], 1)

    def test_mqtt_caido(self):
        self.svc.listener.connected.is_set.return_value = False
        self.svc.listener.down_since = time.time() - 60
        self.assertEstado("ok", "OFF")                    # un parpadeo
        self.svc.listener.down_since = time.time() - 6 * 60
        s = self.assertEstado("problema", "ON", "Frigate")
        self.assertEqual(s["mqtt"], "OFF")
        # Y el aviso existe aunque no haya por dónde publicarlo.
        self.assertIn("mqtt", [a["key"] for a in self.svc.alerts.current])

    def test_mqtt_rechaza_las_credenciales(self):
        li = EventListener(MqttConfig("h"), lambda e: None)
        li._on_connect(mock.Mock(), None, None, mock.Mock(
            is_failure=True, __str__=lambda s: "Not authorized"), None)
        self.assertEqual(li.rejected, "Not authorized")
        li.down_since = time.time() - 6 * 60
        self.svc.listener = li
        self.assertEstado("problema", "ON", "rechaza el usuario o la contraseña")

    def test_frigate_parado_con_el_broker_vivo(self):
        self.svc.listener.frigate_offline_since = time.time() - 6 * 60
        self.assertEstado("problema", "ON", "Frigate está parado")

    def test_nas_caido(self):
        ev = self.grabar()
        os.rename(self.archivo, self.archivo + "-x")
        with open(self.archivo, "w"):                     # nada se puede escribir ahí
            pass
        self.agotar(ev, 8)
        self.assertEqual(self.svc.store.list_failures(), [])
        self.svc.nas_probe.run()
        self.svc.nas_probe.down_since -= 6 * 60
        self.assertEstado("problema", "ON", "NAS")

        os.remove(self.archivo)
        os.rename(self.archivo + "-x", self.archivo)
        self.svc.nas_probe.run()
        self.svc.pipeline.process(ev, retry=True)
        self.assertEstado("ok", "OFF")

    def test_nas_desmontado_no_pierde_la_cola_ni_el_registro(self):
        self.agotar(self.grabar(), 1)
        os.rename(self.archivo, self.archivo + "-x")
        self.agotar_subidas(6)
        self.assertEqual(self.svc.store.count_pending_upload(), (1, 0))
        self.svc.cfg.retention_days_nas = 0
        with self.assertRaises(OSError):
            self.svc.run_purge(dry_run=False)
        self.assertEqual(self.svc.store.totals()["files"], 1)

    def test_dropbox_caido(self):
        self.agotar(self.grabar(), 1)
        self.svc.dropbox.fallos[""] = DropboxNetworkError("sin red")
        self.agotar_subidas(12)
        self.assertEqual(self.svc.store.count_pending_upload(), (1, 0))
        self.assertEstado("ok", "OFF")
        self.svc.cloud.down_since -= 16 * 60
        self.assertEstado("problema", "ON", "Dropbox no responde")
        self.svc.dropbox.fallos.clear()
        self.agotar_subidas(1)
        self.assertEstado("ok", "OFF")

    def test_dropbox_sin_permiso_o_lleno(self):
        self.agotar(self.grabar(), 1)
        for error, texto in ((DropboxAuthError("token revocado"), "autorización"),
                             (DropboxFull("sin espacio"), "lleno")):
            self.svc.dropbox.fallos[""] = error
            self.agotar_subidas(6)
            self.assertEstado("problema", "ON", texto)
            self.assertEqual(self.svc.store.count_pending_upload(), (1, 0))
        self.svc.dropbox.fallos.clear()
        self.agotar_subidas(1)
        self.assertEstado("ok", "OFF")

    def test_la_cola_que_crece_y_no_baja(self):
        base = {"uptime": HORA, "mqtt": {"connected": True}}
        def con(*muestras):
            q = QueueGrowth()
            for t, n in muestras:
                q.add(n, now=t)
            return evaluate(base | {"cloud": {"pending": muestras[-1][1],
                                                "queue_growth": q.as_dict()}}).state
        self.assertEqual(con((0, 100), (1800, 300), (3700, 500)), "problema")
        self.assertEqual(con((0, 900), (1800, 700), (3700, 500)), "ok", "está bajando")
        self.assertEqual(con((0, 100), (1800, 500)), "ok", "una racha de media hora")
        self.assertEqual(con((0, 10), (3700, 90)), "ok", "son cuatro ficheros")

    def test_una_comprobacion_que_no_vuelve_es_una_caida(self):
        p = Probe(lambda: None)
        p._empezada = time.time() - 600
        self.assertFalse(p.as_dict()["ok"])

    def test_la_sonda_del_nas_no_deja_rastro(self):
        check_archive(self.archivo)
        self.assertEqual(os.listdir(self.archivo), [])


class TestSegmentosRotos(Caso):
    def test_uno_malo_no_se_lleva_el_resto(self):
        for segs in (("ok", "vacío"), ("vacío", "ok"), ("ok", "roto"), ("roto", "ok")):
            with self.subTest(segs):
                out = self.svc.pipeline.process(self.grabar(segmentos=segs))
                self.assertIsNone(out.error)
                self.assertEqual(out.gaps, 1, "el hueco tiene que constar")
                self.assertAlmostEqual(out.gap_seconds, 10, delta=1)

    def test_todos_malos_se_da_por_perdido_a_la_primera(self):
        """No hay nada que reintentar: Frigate no lo tiene."""
        self.agotar(self.grabar(segmentos=("vacío", "vacío")), 1)
        f, = self.svc.store.list_failures()
        self.assertEqual(f["attempts"], 1)
        self.assertIn("vacíos o dañados", f["error"])

    def test_si_frigate_lo_borro_mientras_se_reintentaba_se_dice(self):
        self.svc.smb.rechaza.add("Mala")
        ev = self.grabar("Mala")
        self.agotar(ev, 2)
        shutil.rmtree(os.path.join(self.share, "frigate/recordings"))
        self.svc.pipeline.process(ev, retry=True)
        f, = self.svc.store.list_failures()
        self.assertIn("ya no está en Frigate", f["error"])
        self.assertIn("acceso denegado", f["error"])

    def test_un_evento_sin_grabacion_no_es_un_fallo(self):
        ev = Event(f"{self.t0:.1f}-sin", "Timbre", "person", self.t0, self.t0 + 5,
                   0.9, False, True)
        self.agotar(ev, 1)
        self.assertEqual(self.svc.store.list_failures(), [])
        self.assertEstado("ok", "OFF")


class TestRecuperacion(Caso):
    def test_reintentar_a_mano_y_que_salga(self):
        self.fallan(1)
        self.assertEqual(self.svc.retry_failures(), 1)
        self.assertEstado("advertencia", "OFF")     # pulsar no es conseguirlo
        fila, = self.svc.store.retryable_events()
        self.svc.smb.rechaza.clear()
        ev = Event(fila["event_id"], fila["camera"], "person", fila["start_time"],
                   fila["end_time"], 0.9, False, True)
        self.svc.pipeline.process(ev, retry=True)
        s = self.assertEstado("ok", "OFF")
        self.assertEqual(s["sin_sincronizar"], 0)

    def test_reintentar_y_que_vuelva_a_fallar(self):
        self.fallan(1)
        self.envejecer(5)
        antes = self.svc.store.list_failures()[0]["first_at"]
        self.svc.retry_failures()
        fila, = self.svc.store.retryable_events()
        ev = Event(fila["event_id"], "Mala", "person", fila["start_time"],
                   fila["end_time"], 0.9, False, True)
        for _ in range(5):
            self.svc.pipeline.process(ev, retry=True)
        f, = self.svc.store.list_failures()
        self.assertEqual(f["attempts"], 10)
        self.assertEqual(f["first_at"], antes, "contaría como un fallo nuevo")

    def test_dropbox_se_arregla(self):
        self.agotar(self.grabar(), 1)
        self.svc.dropbox.fallos[""] = DropboxError("no")
        self.agotar_subidas()
        self.assertEstado("advertencia", "OFF")
        self.svc.dropbox.fallos.clear()
        self.svc.retry_failures()
        self.agotar_subidas(1)
        self.assertEstado("ok", "OFF")

    def test_marcar_como_revisado(self):
        self.fallan(2)
        a, b = (f["id"] for f in self.svc.store.list_failures())
        self.svc.store.review_failures([a])
        self.assertEstado("advertencia", "OFF", "1 vídeo")
        self.svc.store.review_failures([b])
        s = self.assertEstado("ok", "OFF")
        # Se fue la advertencia, no el hecho.
        self.assertEqual(s["sin_sincronizar"], 2)
        self.assertEqual(self.svc.store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE processed_at IS NOT NULL").fetchone()[0], 0)
        self.svc.store.review_failures([a], reviewed=False)
        self.assertEstado("advertencia", "OFF")

    def test_la_purga_respeta_lo_que_no_llego_a_dropbox(self):
        self.agotar(self.grabar(), 1)
        self.svc.dropbox.fallos[""] = DropboxError("no")
        self.agotar_subidas()
        f, = self.svc.store.list_failures()
        ruta = os.path.join(self.archivo, f["name"])
        self.svc.cfg.retention_days_nas = 0          # todo está vencido
        self.svc.run_purge(dry_run=False)
        self.assertTrue(os.path.exists(ruta), "borró la única copia")
        self.svc.store.review_failures([f["id"]])
        self.svc.run_purge(dry_run=False)
        self.assertFalse(os.path.exists(ruta))
        self.assertEqual(self.svc.store.list_failures(), [])


class TestReinicio(Caso):
    def test_la_advertencia_se_conserva(self):
        self.fallan(2)
        self.svc.store.review_failures([self.svc.store.list_failures()[0]["id"]])
        antes = self.assertEstado("advertencia", "OFF")
        self.reiniciar()
        despues = self.assertEstado("advertencia", "OFF")
        self.assertEqual(antes["motivo"], despues["motivo"])
        self.assertEqual(despues["sin_sincronizar"], 2)

    def test_al_actualizar_aparece_lo_que_ya_estaba_perdido(self):
        """La base de antes no tenía la tabla; el vídeo del 14/10 tiene que
        salir en la lista, y como fallo viejo, no como uno de ahora."""
        viejo = time.time() - 70 * 86400
        c = self.svc.store.conn
        c.execute("INSERT INTO events (event_id,camera,label,start_time,end_time,selected,"
                  " reason,source,discovered_at,attempts,last_error)"
                  " VALUES ('x','Exterior02','person',?,?,1,'','mqtt',?,5,'moov atom')",
                  (viejo, viejo + 53, viejo))
        c.execute("DROP TABLE failures")
        self.reiniciar()
        self.assertEstado("advertencia", "OFF", "Exterior02")
        f, = self.svc.store.list_failures()
        self.assertEqual(f["first_at"], viejo)
        self.svc.store.review_failures([f["id"]])
        self.reiniciar()
        self.assertEstado("ok", "OFF")        # volver a migrar no lo resucita

    def test_arranca_con_frigate_apagado(self):
        ev = self.grabar()
        self.svc.smb.caido = True
        with mock.patch("frigatevault.service.EventListener"):
            self.svc.start()
            try:
                self.assertTrue(self.svc.smb.connect_pending)
                self.svc._on_event(ev)
                time.sleep(1.0)
                self.assertEqual(self.svc.store.totals()["files"], 0)
                self.svc.smb.caido = False
                self.svc.store.conn.execute(
                    "UPDATE events SET next_try_at=NULL, discovered_at=0")
                self.svc._kick.set()
                fin = time.time() + 15
                while time.time() < fin and not self.svc.store.totals()["files"]:
                    time.sleep(0.1)
                self.assertEqual(self.svc.store.totals()["files"], 1)
            finally:
                self.svc._stop.set(); self.svc._kick.set()
                for t in self.svc._threads:
                    t.join(timeout=10)


class TestCola(Caso):
    def test_el_mismo_evento_no_entra_dos_veces(self):
        """Tres copias en la cola gastaban tres intentos de golpe."""
        ev = self.grabar()
        for _ in range(3):
            self.assertTrue(self.svc._enqueue(ev))
        self.assertEqual(self.svc._queue.qsize(), 1)

    def test_lo_que_no_cabe_queda_apuntado(self):
        self.svc._queue.maxsize = 1
        a, b = self.grabar(), self.grabar()
        self.svc._on_event(a); self.svc._on_event(b)
        self.assertEqual([r["event_id"] for r in self.svc.store.pending_events()],
                         [b.event_id])
        self.assertEstado("problema", "ON", "cola")
        # Y deja de ser noticia cuando pasa una hora sin repetirse.
        self.svc.counters.last_dropped_at -= 2 * HORA
        self.assertEstado("ok", "OFF")


class TestErroresDeRed(unittest.TestCase):
    def test_distingue_la_caida_del_fichero(self):
        c = SmbClient(SmbConfig("h", "s", "u", "p"), retries=1, backoff=0.0)
        def lanza(e):
            def f():
                raise e
            return f
        nt = OSError(13, "x"); nt.ntstatus = 0xC00000CC
        for e, clase in ((ConnectionResetError(54, "x"), True), (TimeoutError(), True),
                         (nt, True), (OSError(28, "no cabe"), False),
                         (PermissionError(13, "x"), False)):
            with self.subTest(repr(e)), self.assertRaises(SmbError) as ctx:
                c._retry("p", lanza(e))
            self.assertEqual(isinstance(ctx.exception, SmbUnavailable), clase, repr(e))

    def test_mqtt_sabe_si_frigate_esta_parado(self):
        eventos = []
        li = EventListener(MqttConfig("h", topic="frigate/events"), eventos.append)
        def llega(p):
            li._on_message(None, None, mock.Mock(topic="frigate/available", payload=p))
        llega(b"offline")
        self.assertIsNotNone(li.frigate_offline_since)
        llega(b"online")
        self.assertIsNone(li.frigate_offline_since)
        self.assertEqual((li.messages, eventos), (0, []))


class TestApi(Caso):
    def setUp(self):
        super().setUp()
        self.ruta = os.path.join(self.dir, "config.json")
        with open(self.ruta, "w") as f:
            f.write("{}")
        api._state.update(service=self.svc, config_path=self.ruta)
        self.web = TestClient(api.app)      # sin `with`: no arranca otro servicio

    def test_lista_reintentar_y_revisar(self):
        self.fallan(2)
        r = self.web.get("/api/failures").json()
        self.assertEqual(r["stats"]["unreviewed"], 2)
        a = r["items"][0]["id"]
        self.assertEqual(self.web.post("/api/failures/review", json={"ids": [a]}).json(),
                         {"changed": 1})
        self.assertEqual(self.web.post("/api/failures/retry", json={"ids": [a]}).json(),
                         {"requeued": 1})
        self.assertEqual(self.web.post("/api/failures/review", json={}).json(),
                         {"changed": 2})
        self.assertEqual(self.web.get("/api/status").json()["health"]["state"], "ok")

    def test_los_umbrales_se_guardan_y_se_aplican(self):
        self.fallan(2)
        cuerpo = {"retention_days_nas": 30, "retention_days_dropbox": 7,
                  "max_bytes_nas": 10**12, "pre_padding": 0, "post_padding": 0,
                  "settle_delay": 0, "keep_snapshots": False,
                  "health": {"many": 2, "percent": 1, "percent_min": 3, "burst": 3,
                             "burst_minutes": 60}}
        r = self.web.put("/api/config", json=cuerpo)
        self.assertEqual(r.json()["health"]["many"], 2)
        self.assertEqual(self.web.get("/api/status").json()["health"]["state"], "problema")
        self.assertIn("videos_fallidos", [a["key"] for a in self.svc.tick()
                                          and self.svc.alerts.current])
        # Cambiar la contraseña no puede deshacer lo que se acaba de guardar.
        self.svc.cfg.set_password("otra", self.ruta)
        import json
        with open(self.ruta) as f:
            raw = json.load(f)
        self.assertEqual(raw["health"]["many"], 2)
        self.assertEqual(raw["retention"]["nas_days"], 30)

    def test_un_umbral_absurdo_se_rechaza(self):
        r = self.web.put("/api/config", json={
            "retention_days_nas": 30, "retention_days_dropbox": 7, "max_bytes_nas": 1,
            "pre_padding": 0, "post_padding": 0, "settle_delay": 0,
            "health": {"many": 0}})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
