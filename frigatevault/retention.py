"""Purga: la única parte del sistema que destruye datos.

Dos políticas compiten y manda la que se dispare primero:

* **por tiempo**  — se tira lo que supera la retención en días;
* **por espacio** — se tira lo más antiguo hasta bajar del tope configurado,
  aunque el disco tenga sitio de sobra: el NAS no es solo para esto.

Con el escenario máximo (62 GB/día) y un tope de 3 TB, el límite de espacio llega
a los ~48 días, así que en la práctica manda el espacio y no el tiempo. Por eso
`forecast()` dice siempre cuál de los dos va a saltar antes.

Reglas que este módulo cumple sin excepción:

1. **Borrado cerrado.** Solo se borra lo que está registrado en la base de datos,
   por su ruta exacta. Lo que no está registrado es invisible para el purgador, y
   por tanto intocable. No hay barridos de directorio ni patrones.
2. **Nada fuera del archivo.** Toda ruta se resuelve y se comprueba que cae dentro
   del directorio del archivo antes de tocarla.
3. **Simular antes de borrar.** `plan()` no toca nada; `execute()` hace exactamente
   lo que `plan()` dijo.
4. **Lo borrado no vuelve.** Subir una retención no resucita nada.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field

from .db import FileRow, Store
from .disk_mark import NOMBRE as MARCA_DISCO
from .i18n import N_, tr

log = logging.getLogger(__name__)

# Al cruzar el tope se baja hasta este porcentaje, en vez de quedarse al borde:
# si no, cada fichero nuevo dispararía otra purga.
QUOTA_TARGET = 0.95


class UnsafePath(RuntimeError):
    """Una ruta registrada apunta fuera del archivo. Nunca se borra."""


@dataclass
class Doomed:
    row: FileRow
    reason: str          # "antigüedad" o "espacio"


@dataclass
class PurgePlan:
    archive_dir: str
    doomed: list[Doomed] = field(default_factory=list)
    unsafe: list[FileRow] = field(default_factory=list)
    missing: list[FileRow] = field(default_factory=list)
    total_bytes: int = 0
    quota_bytes: int = 0
    cutoff: float = 0.0

    @property
    def bytes_freed(self) -> int:
        return sum(d.row.size or 0 for d in self.doomed)

    @property
    def by_reason(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for d in self.doomed:
            out[d.reason] = out.get(d.reason, 0) + 1
        return out

    def describe(self) -> str:
        if not self.doomed:
            return "no hay nada que purgar"
        partes = ", ".join(f"{n} por {r}" for r, n in sorted(self.by_reason.items()))
        return (f"{len(self.doomed)} fichero(s) a borrar ({partes}), "
                f"{_human(self.bytes_freed)} a liberar")


@dataclass
class PurgeResult:
    deleted: int = 0
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)
    dirs_removed: int = 0


def _human(n: float) -> str:
    # Base 1024 con las etiquetas que le corresponden: mezclar "GB" decimal con
    # divisiones por 1024 son 300 GB de diferencia en un tope de 3 TB.
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PiB"


class Purger:
    def __init__(self, store: Store, archive_dir: str, *,
                 retention_days: int, max_bytes: int):
        self.store = store
        self.archive_dir = os.path.realpath(archive_dir)
        self.retention_days = retention_days
        self.max_bytes = max_bytes

    # -- seguridad ---------------------------------------------------------

    def resolve(self, rel_path: str) -> str:
        """Ruta absoluta dentro del archivo, o `UnsafePath`.

        Un `rel_path` con `..` o absoluto podría sacar al purgador del archivo.
        No debería ocurrir —las rutas las genera `archive_path`, que sanea— pero
        esta es la última puerta antes de un `os.remove` y no se cruza a ciegas.
        """
        full = os.path.realpath(os.path.join(self.archive_dir, rel_path))
        if full != self.archive_dir and not full.startswith(self.archive_dir + os.sep):
            raise UnsafePath(tr("{0!r} queda fuera de {1}", rel_path, self.archive_dir))
        return full

    # -- planificación -----------------------------------------------------

    def plan(self, *, now: float | None = None) -> PurgePlan:
        """Qué se borraría. No toca nada."""
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        cutoff = now - self.retention_days * 86400
        stored = self.store.files_by_age()   # de más antiguo a más reciente

        plan = PurgePlan(archive_dir=self.archive_dir, cutoff=cutoff,
                         quota_bytes=self.max_bytes,
                         total_bytes=sum(f.size or 0 for f in stored))

        condenados: dict[int, Doomed] = {}

        # Política 1: antigüedad.
        for f in stored:
            if f.event_time < cutoff:
                condenados[f.id] = Doomed(f, N_("antigüedad"))

        # Política 2: espacio. Se cuenta sobre lo que quedaría tras la anterior.
        restante = plan.total_bytes - sum(d.row.size or 0 for d in condenados.values())
        if restante > self.max_bytes:
            objetivo = int(self.max_bytes * QUOTA_TARGET)
            for f in stored:                      # ya viene del más antiguo
                if restante <= objetivo:
                    break
                if f.id in condenados:
                    continue
                condenados[f.id] = Doomed(f, N_("espacio"))
                restante -= f.size or 0

        # Comprobación de seguridad sobre cada candidato, antes de ofrecerlo.
        for d in condenados.values():
            try:
                full = self.resolve(d.row.rel_path)
            except UnsafePath:
                log.error("ruta insegura registrada: %r; no se toca", d.row.rel_path)
                plan.unsafe.append(d.row)
                continue
            if not os.path.exists(full):
                # Alguien lo borró por fuera. Hay que cerrar su tombstone, pero
                # no cuenta como espacio liberado.
                plan.missing.append(d.row)
                continue
            plan.doomed.append(d)

        plan.doomed.sort(key=lambda d: d.row.event_time)
        return plan

    # -- ejecución ---------------------------------------------------------

    def execute(self, plan: PurgePlan, *, dry_run: bool = True,
                prune_dirs: bool = True) -> PurgeResult:
        """Ejecuta exactamente lo que dice `plan`, ni un fichero más."""
        res = PurgeResult()
        if dry_run:
            res.deleted = len(plan.doomed)
            res.bytes_freed = plan.bytes_freed
            return res

        vacios: set[str] = set()
        for d in plan.doomed:
            try:
                full = self.resolve(d.row.rel_path)   # se revalida al borrar
                os.remove(full)
                self.store.mark_purged(d.row.id)
                res.deleted += 1
                res.bytes_freed += d.row.size or 0
                vacios.add(os.path.dirname(full))
            except UnsafePath as e:
                res.errors.append(str(e))
            except FileNotFoundError:
                # Desapareció entre el plan y ahora: el tombstone igual se cierra.
                self.store.mark_purged(d.row.id)
            except OSError as e:
                res.errors.append(f"{d.row.rel_path}: {e}")

        # Los que ya no estaban en disco: cerrar su registro.
        for row in plan.missing:
            self.store.mark_purged(row.id)

        if prune_dirs:
            res.dirs_removed = self._prune(vacios)
        return res

    def _prune(self, dirs: set[str]) -> int:
        """Quita directorios que hayan quedado vacíos, hacia arriba.

        Solo `rmdir`, que falla si el directorio tiene algo: es imposible que se
        lleve por delante ficheros que no tocaba.
        """
        quitados = 0
        for d in sorted(dirs, key=len, reverse=True):
            actual = d
            while actual.startswith(self.archive_dir + os.sep):
                try:
                    os.rmdir(actual)
                    quitados += 1
                except OSError:
                    break        # no está vacío, o no existe: parar de subir
                actual = os.path.dirname(actual)
        return quitados

    # -- reconciliación ----------------------------------------------------

    def reconcile(self) -> dict:
        """Compara lo que hay en disco con lo que consta registrado.

        Existe porque la Regla 1 tiene una consecuencia incómoda: un fichero que
        no esté registrado es intocable para el purgador, así que ocupa espacio
        que nunca se reclamará, y además la cuota se calcula sobre menos de lo
        que realmente hay. Pueden aparecer si se pierde la base de datos o si el
        proceso muere entre escribir el fichero y registrarlo.

        No borra nada: solo informa. Adoptarlos (registrarlos para que entren en
        la retención normal) es una decisión con consecuencias, y la toma quien
        mira el informe.
        """
        registrados = {f.rel_path: f
                       for f in self.store.files_by_age(include_protected=True)}
        en_disco: dict[str, int] = {}
        for root, _, files in os.walk(self.archive_dir):
            for f in files:
                full = os.path.join(root, f)
                if f.endswith(".part") or f == MARCA_DISCO:
                    continue      # ensamblado a medias o la marca: no son huérfanos
                try:
                    en_disco[os.path.relpath(full, self.archive_dir)] = os.path.getsize(full)
                except OSError:
                    continue

        huerfanos = sorted(set(en_disco) - set(registrados))
        fantasmas = sorted(set(registrados) - set(en_disco))
        return {
            "on_disk": len(en_disco),
            "registered": len(registrados),
            "orphans": huerfanos,
            "orphan_bytes": sum(en_disco[h] for h in huerfanos),
            "ghosts": fantasmas,
            "disk_bytes": sum(en_disco.values()),
            "registered_bytes": sum(f.size or 0 for f in registrados.values()),
        }

    def adopt(self, rel_paths: list[str], *, event_id: str = "adoptado") -> int:
        """Registra huérfanos para que la retención pueda con ellos.

        La fecha del suceso se saca de la propia ruta, que la lleva; si no se
        puede, se usa el mtime, que es peor pero es lo que hay.
        """
        from .paths import event_epoch

        n = 0
        for rel in rel_paths:
            full = self.resolve(rel)
            if not os.path.exists(full):
                continue
            nombre = os.path.basename(rel)
            cuando = None
            partes = nombre.rsplit("-", 2)
            if len(partes) == 3:
                try:
                    cuando = event_epoch(f"{partes[1]}-{partes[2].rsplit('.', 1)[0]}")
                except ValueError:
                    cuando = None
            if cuando is None:
                cuando = os.path.getmtime(full)
            kind = ("video" if rel.endswith(".mp4")
                    else "clean" if rel.endswith(".webp") else "snapshot")
            self.store.add_file(event_id, kind, rel, cuando, size=os.path.getsize(full))
            n += 1
        return n

    # -- previsión ---------------------------------------------------------

    def forecast(self, *, daily_bytes: float | None = None,
                 now: float | None = None) -> dict:
        """Cuál de las dos políticas va a saltar antes, y en cuántos días.

        Sin esto, configurar 180 días de retención con un tope que se llena en 48
        no significa nada, y no hay forma de saberlo hasta que el disco se llena.
        """
        # `or` no vale: un `now` de 0 es falso y se acabaría usando la
        # hora actual en su lugar, que es justo lo que el parámetro
        # existe para evitar.
        now = time.time() if now is None else now
        t = self.store.totals()
        usados = t["bytes"]

        if daily_bytes is None:
            # Ritmo observado: lo archivado entre el elemento más antiguo y el
            # más reciente que tengamos.
            span = (t["newest"] or now) - (t["oldest"] or now)
            daily_bytes = (usados / (span / 86400)) if span > 3600 else 0.0

        libre = max(0, self.max_bytes - usados)
        dias_espacio = (libre / daily_bytes) if daily_bytes > 0 else float("inf")
        edad_mas_viejo = (now - t["oldest"]) / 86400 if t["oldest"] else 0.0
        dias_tiempo = max(0.0, self.retention_days - edad_mas_viejo)

        if dias_espacio < dias_tiempo:
            manda, dias = N_("espacio"), dias_espacio
        else:
            manda, dias = N_("tiempo"), dias_tiempo

        return {
            "used_bytes": usados,
            "quota_bytes": self.max_bytes,
            "daily_bytes": daily_bytes,
            "days_until_quota": dias_espacio,
            "days_until_age": dias_tiempo,
            "binding": manda,
            "days": dias,
            "retention_days": self.retention_days,
            # Con el archivo ya lleno, purgar es la rutina de cada día y no algo
            # que esté por llegar: los avisos lo necesitan para callarse.
            "purging": self.store.has_purged(),
        }
