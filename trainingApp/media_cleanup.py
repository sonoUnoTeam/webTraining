"""
Limpieza de los archivos de las preguntas: una sola copia por contenido y sin huérfanos.

Para cada contenido que usa alguna pregunta se deja un único archivo en la estructura por hash
(`<carpeta>/<hash>/<nombre>`, la misma que usa ContentHashStorage al subir) y todas las preguntas
pasan a apuntar a él. Las copias sobrantes y los archivos que ninguna pregunta usa no se borran: se
mueven a MEDIA_QUARANTINE_ROOT/<ejecución>/ (fuera de MEDIA_ROOT, así no se publican en /media/).

Cada ejecución guarda en su carpeta un `manifest.json` con lo que hizo: alcanza para deshacerla
(`undo`) mientras la cuarentena exista. Cuando ya no hace falta, `purge` borra esa carpeta.
"""

import json
import os
import posixpath
import re
import shutil
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .media_audit import audit_media, human_size, question_references
from .media_storage import (
    MEDIA_FOLDERS,
    MEDIA_KINDS,
    hashed_folder,
    in_hashed_layout,
)
from .models import TrainingQuestion

MANIFEST = "manifest.json"
RUN_ID = re.compile(r"^\d{8}-\d{6}$")
QUESTION_FIELDS = tuple(field_name for _folder, field_name in MEDIA_KINDS.values())


class CleanupError(Exception):
    pass


def media_path(relative):
    return os.path.join(settings.MEDIA_ROOT, *relative.split("/"))


def quarantine_dir(run_id):
    if not RUN_ID.match(run_id or ""):
        raise CleanupError(f"Invalid run id: {run_id!r} (expected YYYYMMDD-HHMMSS)")
    return os.path.join(settings.MEDIA_QUARANTINE_ROOT, run_id)


def base_folder(relative):
    return next(folder for folder in MEDIA_FOLDERS if relative.startswith(folder + "/"))


@dataclass
class ContentGroup:
    """Archivos con el mismo contenido en una misma carpeta (imágenes o sonidos)."""

    digest: str
    paths: list
    target: str = ""  # archivo que queda; vacío si ninguna pregunta usa el contenido

    def source(self):
        """Archivo que se copia al destino (si el destino todavía no existe)."""
        return self.target if self.target in self.paths else self.paths[0]


@dataclass
class CleanupPlan:
    groups: list = field(default_factory=list)
    references: dict = field(default_factory=dict)
    sizes: dict = field(default_factory=dict)

    @property
    def to_copy(self):
        return [g for g in self.groups if g.target and g.target not in g.paths]

    @property
    def to_quarantine(self):
        return sorted(p for g in self.groups for p in g.paths if p != g.target)

    @property
    def to_reassign(self):
        """Rutas usadas por preguntas que cambian -> ruta nueva."""
        return {
            path: group.target
            for group in self.groups
            if group.target
            for path in group.paths
            if path != group.target and path in self.references
        }

    def freed_bytes(self):
        return sum(self.sizes[path] for path in self.to_quarantine) - sum(
            self.sizes[group.source()] for group in self.to_copy
        )

    def summary_lines(self):
        used = [g for g in self.groups if g.target]
        fields = sum(len(self.references[path]) for path in self.to_reassign)
        return [
            f"Contents used by questions: {len(used)}",
            f"  files to copy into the content layout: {len(self.to_copy)}",
            f"  question paths to update: {len(self.to_reassign)} ({fields} question fields)",
            f"Files to move to quarantine: {len(self.to_quarantine)}",
            f"Disk space freed in MEDIA_ROOT: {human_size(self.freed_bytes())}",
        ]


def target_name(folder, digest, paths):
    """Destino de un contenido: el que ya está en la estructura por hash, o uno nuevo con el nombre más corto."""
    for path in paths:
        if in_hashed_layout(path, digest):
            return path
    name = min((posixpath.basename(p) for p in paths), key=lambda n: (len(n), n))
    target_folder = hashed_folder(folder, digest)
    max_name = 255 - len(target_folder) - 1
    if len(name) > max_name:
        stem, ext = posixpath.splitext(name)
        name = stem[: max_name - len(ext)] + ext
    return f"{target_folder}/{name}"


def build_plan():
    audit = audit_media()
    plan = CleanupPlan(references=audit.references, sizes=audit.sizes)
    for digest, paths in sorted(audit.by_hash.items()):
        by_folder = {}
        for path in paths:
            by_folder.setdefault(base_folder(path), []).append(path)
        for folder, folder_paths in sorted(by_folder.items()):
            folder_paths = sorted(folder_paths)
            used = any(path in audit.references for path in folder_paths)
            plan.groups.append(
                ContentGroup(
                    digest=digest,
                    paths=folder_paths,
                    target=target_name(folder, digest, folder_paths) if used else "",
                )
            )
    return plan


def write_manifest(directory, manifest):
    with open(os.path.join(directory, MANIFEST), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)


def read_manifest(run_id):
    path = os.path.join(quarantine_dir(run_id), MANIFEST)
    if not os.path.isfile(path):
        raise CleanupError(
            f"Run {run_id} not found in {settings.MEDIA_QUARANTINE_ROOT}"
        )
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def move_file(source, destination):
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.move(source, destination)


def remove_empty_dirs(relative_path):
    """Borra las carpetas vacías que quedan de un archivo (hasta la carpeta del tipo)."""
    directory = posixpath.dirname(relative_path)
    while directory not in MEDIA_FOLDERS and directory:
        full = media_path(directory)
        if not os.path.isdir(full) or os.listdir(full):
            return
        os.rmdir(full)
        directory = posixpath.dirname(directory)


def apply_plan(plan, run_id=None):
    """
    Aplica el plan y devuelve el manifiesto de la ejecución.

    Cada copia y cada movimiento se anotan en el manifiesto (en disco) antes de hacerse: si la
    ejecución se corta a mitad de camino, `undo` igual sabe qué archivos buscar en la cuarentena.
    """
    run_id = run_id or timezone.now().strftime("%Y%m%d-%H%M%S")
    directory = quarantine_dir(run_id)
    try:
        os.makedirs(directory, exist_ok=False)
    except FileExistsError as error:
        raise CleanupError(
            f"Run {run_id} already exists in {settings.MEDIA_QUARANTINE_ROOT}; try again"
        ) from error
    manifest = {
        "run": run_id,
        "status": "started",
        "copied": [],
        "reassigned": [],
        "quarantined": [],
    }
    write_manifest(directory, manifest)

    # 1. Copiar cada contenido usado a su destino (las rutas viejas siguen sirviendo mientras tanto)
    for group in plan.to_copy:
        destination = media_path(group.target)
        if not os.path.exists(destination):
            manifest["copied"].append(group.target)
            write_manifest(directory, manifest)
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.copy2(media_path(group.source()), destination)

    # 2. Apuntar las preguntas al destino. La comparación de rutas se hace en Python: con la
    # collation de MariaDB (sin distinguir mayúsculas) `Plot.png` y `plot.png` serían iguales.
    reassign = plan.to_reassign
    with transaction.atomic():
        for field_name in QUESTION_FIELDS:
            rows = TrainingQuestion.objects.filter(
                **{f"{field_name}__in": list(reassign)}
            ).values_list("pk", field_name)
            for pk, old in rows:
                if old not in reassign:
                    continue
                new = reassign[old]
                TrainingQuestion.objects.filter(pk=pk).update(**{field_name: new})
                manifest["reassigned"].append(
                    {"question": pk, "field": field_name, "old": old, "new": new}
                )
        manifest["status"] = "reassigned"
        write_manifest(directory, manifest)

    # 3. Mover a cuarentena lo que no usa ninguna pregunta (se vuelve a consultar por si algo cambió)
    referenced = set(question_references())
    for path in plan.to_quarantine:
        if path in referenced or not os.path.isfile(media_path(path)):
            continue
        manifest["quarantined"].append(path)
        write_manifest(directory, manifest)
        move_file(media_path(path), os.path.join(directory, *path.split("/")))
        remove_empty_dirs(path)
    manifest["status"] = "applied"
    write_manifest(directory, manifest)
    return manifest


def undo_run(run_id):
    """Deja los archivos y las rutas de las preguntas como estaban antes de la ejecución."""
    manifest = read_manifest(run_id)
    if manifest["status"] == "undone":
        raise CleanupError(f"Run {run_id} was already undone")
    directory = quarantine_dir(run_id)
    restored = []
    for path in manifest["quarantined"]:
        source = os.path.join(directory, *path.split("/"))
        if os.path.isfile(source) and not os.path.exists(media_path(path)):
            move_file(source, media_path(path))
            restored.append(path)
    with transaction.atomic():
        for row in manifest["reassigned"]:
            # Solo si la pregunta sigue con la ruta que le puso la ejecución (comparada en Python
            # por la collation de MariaDB, que no distingue mayúsculas)
            current = (
                TrainingQuestion.objects.filter(pk=row["question"])
                .values_list(row["field"], flat=True)
                .first()
            )
            if current == row["new"]:
                TrainingQuestion.objects.filter(pk=row["question"]).update(
                    **{row["field"]: row["old"]}
                )
    referenced = set(question_references())
    removed = []
    for path in manifest["copied"]:
        if path not in referenced and os.path.isfile(media_path(path)):
            os.remove(media_path(path))
            remove_empty_dirs(path)
            removed.append(path)
    manifest["status"] = "undone"
    write_manifest(directory, manifest)
    return {"restored": restored, "removed": removed, "manifest": manifest}


def purge_run(run_id):
    """
    Borra definitivamente la cuarentena de una ejecución aplicada o deshecha (tras `undo` pueden
    quedar archivos que no se restauraron porque su ruta original ya estaba ocupada).
    """
    manifest = read_manifest(run_id)
    if manifest["status"] not in ("applied", "undone"):
        raise CleanupError(
            f"Run {run_id} has status {manifest['status']!r}; "
            "only applied or undone runs can be purged"
        )
    shutil.rmtree(quarantine_dir(run_id))
    return manifest


def list_runs():
    root = settings.MEDIA_QUARANTINE_ROOT
    if not os.path.isdir(root):
        return []
    runs = []
    for run_id in sorted(os.listdir(root)):
        if RUN_ID.match(run_id) and os.path.isfile(
            os.path.join(root, run_id, MANIFEST)
        ):
            runs.append(read_manifest(run_id))
    return runs
