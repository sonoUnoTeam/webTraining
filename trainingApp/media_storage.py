"""
Archivos de las preguntas (imágenes y sonidos) guardados por contenido.

Cada archivo se guarda en `<carpeta>/<hash>/<nombre original>`, donde `<hash>` son los primeros
16 caracteres del SHA-256 de su contenido. Subir otra vez el mismo contenido (con el mismo u otro
nombre) devuelve la ruta que ya existe y no escribe una copia nueva. Por eso un archivo puede estar en
varias preguntas: nunca se borra al borrar o editar una; los que quedan sin uso los aparta el comando
`media_cleanup`, que cuenta las referencias en ese momento.

Este módulo no importa modelos (models.py lo usa en la definición de los campos).
"""

import hashlib
import os
import posixpath

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible

HASH_LENGTH = 16

# Tipo de archivo -> (carpeta en MEDIA_ROOT, campo de TrainingQuestion)
MEDIA_KINDS = {
    "image": ("trainingApp/images", "deploy_image"),
    "sound": ("trainingApp/sound", "deploy_sound"),
}
MEDIA_FOLDERS = tuple(folder for folder, _field in MEDIA_KINDS.values())
# Archivos de la página del tutorial: los usan las plantillas, no las preguntas
EXCLUDED_FOLDERS = tuple(f"{folder}/tutorial" for folder in MEDIA_FOLDERS)


def content_hash(chunks):
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return digest.hexdigest()


def file_sha256(path):
    with open(path, "rb") as handle:
        return content_hash(iter(lambda: handle.read(1024 * 1024), b""))


def is_excluded(relative_dir):
    return any(
        relative_dir == folder or relative_dir.startswith(folder + "/")
        for folder in EXCLUDED_FOLDERS
    )


def hashed_folder(folder, digest):
    return f"{folder}/{digest[:HASH_LENGTH]}"


def in_hashed_layout(relative_path, digest):
    """True si el archivo ya está en `<carpeta>/<hash de su contenido>/<nombre>`."""
    return posixpath.basename(posixpath.dirname(relative_path)) == digest[:HASH_LENGTH]


@deconstructible
class ContentHashStorage(FileSystemStorage):
    """FileSystemStorage que guarda una sola copia por contenido (ver docstring del módulo)."""

    def save(self, name, content, max_length=None):
        if name is None:
            name = content.name
        # generate_filename usa os.path: en Windows la ruta llega con barras invertidas
        name = name.replace("\\", "/")
        digest = content_hash(content.chunks())
        content.seek(0)
        folder = hashed_folder(posixpath.dirname(name), digest)
        existing = self.existing_file(folder)
        if existing:
            return existing
        return super().save(
            posixpath.join(folder, posixpath.basename(name)), content, max_length
        )

    def existing_file(self, folder):
        """Archivo ya guardado con ese contenido (la carpeta del hash), o None."""
        if not self.exists(folder):
            return None
        _dirs, files = self.listdir(folder)
        return f"{folder}/{min(files)}" if files else None


question_media_storage = ContentHashStorage()


def library_files(kind):
    """Archivos de un tipo en disco (rutas relativas a MEDIA_ROOT), sin los del tutorial."""
    folder = MEDIA_KINDS[kind][0]
    root = settings.MEDIA_ROOT
    found = []
    for dirpath, _dirnames, filenames in os.walk(os.path.join(root, folder)):
        relative_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if is_excluded(relative_dir):
            continue
        found.extend(f"{relative_dir}/{filename}" for filename in filenames)
    return sorted(found, key=lambda path: (posixpath.basename(path).lower(), path))


def has_valid_name(path):
    """
    False si el nombre no se pudo decodificar del disco.

    Pasa con nombres no ASCII cuando el proceso corre sin locale UTF-8 (p. ej. Apache/mod_wsgi con
    LANG=C): Python los lee con caracteres sustitutos y no se pueden poner en una URL ni en el HTML.
    """
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def readable_name(path):
    """Nombre del archivo para mostrar aunque no se haya podido decodificar (bytes UTF-8 originales)."""
    name = posixpath.basename(path)
    try:
        raw = name.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raw = name.encode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


def is_library_file(kind, path):
    """Valida una ruta elegida en la biblioteca: dentro de la carpeta del tipo y existente en disco."""
    folder = MEDIA_KINDS[kind][0]
    normalized = posixpath.normpath(path or "")
    if normalized != path or not normalized.startswith(folder + "/"):
        return False
    if is_excluded(posixpath.dirname(normalized)):
        return False
    return os.path.isfile(os.path.join(settings.MEDIA_ROOT, normalized))
