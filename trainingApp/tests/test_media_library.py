"""
Archivos de las preguntas guardados por contenido: una sola copia por contenido al subir, biblioteca
de medios para reutilizarlos desde el admin y limpieza de copias y huérfanos (media_cleanup).
"""

import os
import shutil
import tempfile
from io import StringIO
from unittest import mock

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from trainingApp import media_cleanup
from trainingApp.media_storage import (
    file_sha256,
    hashed_folder,
    is_library_file,
    question_media_storage,
)
from trainingApp.models import TrainingQuestion
from trainingApp.tests.factories import add_block, make_training, simple_static_storage
from trainingApp.tests.test_admin import (
    ContentAdminTestCase,
    admin_url,
    form_data,
)


class TempMediaMixin:
    """MEDIA_ROOT y cuarentena en carpetas temporales."""

    def setUp(self):
        super().setUp()
        self.media_root = tempfile.mkdtemp()
        quarantine_root = tempfile.mkdtemp()
        for directory in (self.media_root, quarantine_root):
            self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        media_override = override_settings(
            MEDIA_ROOT=self.media_root, MEDIA_QUARANTINE_ROOT=quarantine_root
        )
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.quarantine_root = quarantine_root

    def write(self, relative, content):
        path = os.path.join(self.media_root, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content)
        return relative

    def exists(self, relative):
        return os.path.isfile(os.path.join(self.media_root, *relative.split("/")))

    def media_files(self):
        return sorted(
            os.path.relpath(os.path.join(dirpath, name), self.media_root).replace(
                os.sep, "/"
            )
            for dirpath, _dirs, names in os.walk(self.media_root)
            for name in names
        )


class ContentHashStorageTests(TempMediaMixin, TestCase):

    def test_same_content_is_stored_once(self):
        first = question_media_storage.save(
            "trainingApp/sound/sierra.mp3", ContentFile(b"saw")
        )
        again = question_media_storage.save(
            "trainingApp/sound/sierra.mp3", ContentFile(b"saw")
        )
        renamed = question_media_storage.save(
            "trainingApp/sound/copy (2).mp3", ContentFile(b"saw")
        )
        self.assertEqual(first, again)
        self.assertEqual(first, renamed)
        self.assertTrue(first.startswith("trainingApp/sound/"))
        self.assertTrue(first.endswith("/sierra.mp3"))
        self.assertEqual(self.media_files(), [first])

    def test_different_content_gets_its_own_folder(self):
        first = question_media_storage.save(
            "trainingApp/sound/x.mp3", ContentFile(b"one")
        )
        second = question_media_storage.save(
            "trainingApp/sound/x.mp3", ContentFile(b"two")
        )
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.media_files()), 2)

    def test_deleting_a_question_keeps_a_shared_file(self):
        block = add_block(make_training("T", blocks=0), "B", questions=0)
        first = TrainingQuestion(block=block, question="Q1")
        first.deploy_sound.save("s.mp3", ContentFile(b"shared"), save=True)
        second = TrainingQuestion(block=block, question="Q2")
        second.deploy_sound.save("other-name.mp3", ContentFile(b"shared"), save=True)
        self.assertEqual(first.deploy_sound.name, second.deploy_sound.name)

        first.delete()
        self.assertTrue(self.exists(second.deploy_sound.name))

    def test_library_file_validation(self):
        valid = self.write("trainingApp/images/abc/plot.png", b"png")
        self.write("trainingApp/images/tutorial/seno.png", b"png")
        self.write("other/secret.txt", b"x")
        self.assertTrue(is_library_file("image", valid))
        for path in (
            "trainingApp/images/tutorial/seno.png",
            "trainingApp/images/../../other/secret.txt",
            "other/secret.txt",
            "trainingApp/images/missing.png",
            valid.replace("images", "sound"),
            "",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_library_file("image", path))
        self.assertFalse(is_library_file("sound", valid))


@simple_static_storage
class MediaLibraryAdminTests(TempMediaMixin, ContentAdminTestCase):

    def setUp(self):
        super().setUp()
        self.question = self.block.trainingquestion_set.first()
        self.sound = self.write("trainingApp/sound/aaa/sierra.mp3", b"saw")
        self.image = self.write("trainingApp/images/bbb/sierraplot.png", b"png")
        self.unused = self.write("trainingApp/images/ccc/unused.png", b"png2")
        self.write("trainingApp/images/tutorial/seno.png", b"tutorial")
        TrainingQuestion.objects.filter(pk=self.question.pk).update(
            deploy_image=self.image
        )
        self.url = reverse("admin:trainingApp_trainingquestion_media_library")

    def test_library_lists_images_with_usage(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.context["items"]]
        self.assertEqual(names, ["sierraplot.png", "unused.png"])
        uses = {item["name"]: item["uses"] for item in response.context["items"]}
        self.assertEqual(uses, {"sierraplot.png": 1, "unused.png": 0})
        self.assertNotContains(response, "seno.png")
        self.assertNotContains(response, "data-pick")

    def test_library_filters_by_kind_name_and_usage(self):
        sounds = self.client.get(self.url, {"kind": "sound"}).context["items"]
        self.assertEqual([item["path"] for item in sounds], [self.sound])
        by_name = self.client.get(self.url, {"q": "UNUS"}).context["items"]
        self.assertEqual([item["path"] for item in by_name], [self.unused])
        unused = self.client.get(self.url, {"usage": "unused"}).context["items"]
        self.assertEqual([item["path"] for item in unused], [self.unused])

    def test_library_survives_undecodable_file_names(self):
        # "gráfico.png" leído del disco sin locale UTF-8: los bytes no ASCII quedan como sustitutos
        undecodable = "trainingApp/images/ddd/gr\udcc3\udca1fico.png"
        files = [self.image, self.unused, undecodable]
        with mock.patch("trainingApp.admin_views.library_files", return_value=files):
            for params in ({}, {"usage": "unused"}, {"target": "id_reuse_image"}):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "gráfico.png")
                self.assertContains(response, "cannot read this file name")
            # En el selector no se puede elegir: solo los dos archivos válidos tienen botón
            self.assertContains(response, "data-pick=", count=2)

    def test_picker_mode_only_accepts_field_ids(self):
        picker = self.client.get(self.url, {"target": "id_reuse_image"})
        self.assertContains(picker, f'data-pick="{self.image}"')
        self.assertTrue(picker.context["is_popup"])
        injected = self.client.get(self.url, {"target": '"><script>alert(1)</script>'})
        self.assertEqual(injected.context["target"], "")
        self.assertNotContains(injected, "<script>alert(1)")

    def test_usage_link_filters_questions(self):
        item = self.client.get(self.url).context["items"][0]
        response = self.client.get(item["questions_url"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].queryset), [self.question])

    def test_library_requires_question_permission(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_question_form_reuses_a_library_file(self):
        url = admin_url("trainingquestion", "change", self.question.pk)
        page = self.client.get(url)
        self.assertContains(page, "Browse library")
        data = form_data(page)
        data["reuse_sound"] = self.sound
        self.assert_saved(self.client.post(url, data))
        self.question.refresh_from_db()
        self.assertEqual(self.question.deploy_sound.name, self.sound)
        self.assertEqual(self.question.deploy_image.name, self.image)

    def test_question_form_rejects_paths_outside_the_library(self):
        url = admin_url("trainingquestion", "change", self.question.pk)
        data = form_data(self.client.get(url))
        data["reuse_image"] = "trainingApp/images/tutorial/seno.png"
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("reuse_image", response.context["adminform"].form.errors)

    def test_question_form_rejects_upload_and_reuse_together(self):
        url = admin_url("trainingquestion", "change", self.question.pk)
        data = form_data(self.client.get(url))
        data["reuse_sound"] = self.sound
        data["deploy_sound"] = ContentFile(b"new", name="new.mp3")
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("reuse_sound", response.context["adminform"].form.errors)

    def test_block_inline_reuses_a_library_file(self):
        url = admin_url("trainingblock", "change", self.block.pk)
        data = form_data(self.client.get(url))
        prefix = "trainingquestion_set"
        index = next(
            i
            for i in range(int(data[f"{prefix}-TOTAL_FORMS"]))
            if str(data.get(f"{prefix}-{i}-id")) == str(self.question.pk)
        )
        data[f"{prefix}-{index}-reuse_sound"] = self.sound
        self.assert_saved(self.client.post(url, data))
        self.question.refresh_from_db()
        self.assertEqual(self.question.deploy_sound.name, self.sound)


class MediaCleanupTests(TempMediaMixin, TestCase):

    def setUp(self):
        super().setUp()
        block = add_block(make_training("T", blocks=0), "B", questions=0)
        # Estructura vieja: misma subida guardada con sufijos de Django
        self.write("trainingApp/sound/saw.mp3", b"saw")
        self.write("trainingApp/sound/saw_Ab3dE9x.mp3", b"saw")
        self.write("trainingApp/sound/sine.mp3", b"sine")
        self.write("trainingApp/images/plot.png", b"plot")
        self.write("trainingApp/images/orphan.png", b"orphan")
        self.write("trainingApp/images/tutorial/seno.png", b"tutorial")
        self.q1 = TrainingQuestion.objects.create(
            block=block,
            question="Q1",
            deploy_sound="trainingApp/sound/saw.mp3",
            deploy_image="trainingApp/images/plot.png",
        )
        self.q2 = TrainingQuestion.objects.create(
            block=block, question="Q2", deploy_sound="trainingApp/sound/saw_Ab3dE9x.mp3"
        )
        # Ruta compartida (como tras duplicar un training)
        self.q3 = TrainingQuestion.objects.create(
            block=block, question="Q3", deploy_sound="trainingApp/sound/sine.mp3"
        )
        self.q4 = TrainingQuestion.objects.create(
            block=block, question="Q4", deploy_sound="trainingApp/sound/sine.mp3"
        )
        self.saw_target = (
            hashed_folder(
                "trainingApp/sound",
                file_sha256(os.path.join(self.media_root, "trainingApp/sound/saw.mp3")),
            )
            + "/saw.mp3"
        )
        self.before = {
            q.pk: (q.deploy_sound.name, q.deploy_image.name)
            for q in TrainingQuestion.objects.all()
        }
        self.files_before = self.media_files()

    def paths(self):
        return {
            q.pk: (q.deploy_sound.name, q.deploy_image.name)
            for q in TrainingQuestion.objects.all()
        }

    def test_dry_run_changes_nothing(self):
        out = StringIO()
        call_command("media_cleanup", stdout=out)
        self.assertIn("Dry run", out.getvalue())
        self.assertEqual(self.media_files(), self.files_before)
        self.assertEqual(self.paths(), self.before)
        self.assertEqual(os.listdir(self.quarantine_root), [])

    def test_apply_keeps_one_file_per_content_and_quarantines_the_rest(self):
        manifest = media_cleanup.apply_plan(media_cleanup.build_plan())

        self.q1.refresh_from_db()
        self.q2.refresh_from_db()
        self.assertEqual(self.q1.deploy_sound.name, self.saw_target)
        self.assertEqual(self.q2.deploy_sound.name, self.saw_target)
        self.assertEqual(self.paths()[self.q3.pk][0], self.paths()[self.q4.pk][0])
        # Todas las rutas usadas existen y no queda nada sin uso en MEDIA_ROOT
        used = {name for pair in self.paths().values() for name in pair if name}
        self.assertTrue(all(self.exists(path) for path in used))
        self.assertEqual(
            set(self.media_files()), used | {"trainingApp/images/tutorial/seno.png"}
        )
        self.assertIn("trainingApp/images/orphan.png", manifest["quarantined"])
        self.assertIn("trainingApp/sound/saw_Ab3dE9x.mp3", manifest["quarantined"])
        quarantined = os.path.join(
            self.quarantine_root, manifest["run"], "trainingApp", "images", "orphan.png"
        )
        self.assertTrue(os.path.isfile(quarantined))
        # Volver a correrlo no tiene nada que hacer
        plan = media_cleanup.build_plan()
        self.assertEqual(
            (plan.to_copy, plan.to_quarantine, plan.to_reassign), ([], [], {})
        )

    def test_uploading_after_cleanup_reuses_the_unified_file(self):
        media_cleanup.apply_plan(media_cleanup.build_plan())
        saved = question_media_storage.save(
            "trainingApp/sound/saw (copy).mp3", ContentFile(b"saw")
        )
        self.assertEqual(saved, self.saw_target)

    def test_undo_restores_files_and_question_paths(self):
        manifest = media_cleanup.apply_plan(media_cleanup.build_plan())
        out = StringIO()
        call_command("media_cleanup", undo=manifest["run"], stdout=out)
        self.assertEqual(self.paths(), self.before)
        self.assertEqual(self.media_files(), self.files_before)
        with self.assertRaises(CommandError):
            call_command("media_cleanup", undo=manifest["run"], stdout=StringIO())
        # Una ejecución deshecha también se puede purgar
        call_command("media_cleanup", purge=manifest["run"], stdout=StringIO())
        self.assertEqual(os.listdir(self.quarantine_root), [])

    def test_undo_after_an_interrupted_apply_restores_moved_files(self):
        real_move = media_cleanup.move_file
        calls = []

        def failing_move(source, destination):
            # Mueve el primer archivo y se corta en el segundo
            if calls:
                raise OSError("disk full")
            calls.append(source)
            real_move(source, destination)

        with (
            mock.patch.object(media_cleanup, "move_file", failing_move),
            self.assertRaises(OSError),
        ):
            media_cleanup.apply_plan(
                media_cleanup.build_plan(), run_id="20260101-000000"
            )
        media_cleanup.undo_run("20260101-000000")
        self.assertEqual(self.paths(), self.before)
        self.assertEqual(self.media_files(), self.files_before)

    def test_apply_does_not_touch_paths_that_differ_only_in_case(self):
        # Ruta que solo difiere en mayúsculas de una que se reasigna (sin archivo: en Windows
        # el disco no distingue mayúsculas; acá importa solo la base de datos)
        other_path = "trainingApp/sound/SAW_Ab3dE9x.mp3"
        other = TrainingQuestion.objects.create(
            block=self.q1.block, question="Q5", deploy_sound=other_path
        )
        plan = media_cleanup.build_plan()
        self.assertIn("trainingApp/sound/saw_Ab3dE9x.mp3", plan.to_reassign)
        self.assertNotIn(other_path, plan.to_reassign)
        original_filter = TrainingQuestion.objects.filter

        def case_insensitive_filter(*args, **kwargs):
            # Simula la collation de MariaDB en el filtro `__in`
            lookup = kwargs.pop("deploy_sound__in", None)
            if lookup is None:
                return original_filter(*args, **kwargs)
            lowered = {path.lower() for path in lookup}
            pks = [
                q.pk
                for q in TrainingQuestion.objects.all()
                if q.deploy_sound.name.lower() in lowered
            ]
            return original_filter(*args, pk__in=pks, **kwargs)

        with mock.patch.object(
            TrainingQuestion.objects, "filter", side_effect=case_insensitive_filter
        ):
            manifest = media_cleanup.apply_plan(plan)
        other.refresh_from_db()
        self.assertEqual(other.deploy_sound.name, other_path)
        self.assertNotIn(other.pk, [row["question"] for row in manifest["reassigned"]])

    def test_two_runs_with_the_same_id_fail_cleanly(self):
        media_cleanup.apply_plan(media_cleanup.build_plan(), run_id="20260101-000000")
        with self.assertRaises(media_cleanup.CleanupError):
            media_cleanup.apply_plan(
                media_cleanup.build_plan(), run_id="20260101-000000"
            )

    def test_purge_deletes_the_quarantine_of_an_applied_run(self):
        manifest = media_cleanup.apply_plan(media_cleanup.build_plan())
        out = StringIO()
        call_command("media_cleanup", list=True, stdout=out)
        self.assertIn(f"{manifest['run']}  applied", out.getvalue())
        call_command("media_cleanup", purge=manifest["run"], stdout=StringIO())
        self.assertEqual(os.listdir(self.quarantine_root), [])

    def test_run_ids_cannot_escape_the_quarantine(self):
        for run_id in ("../media", "20260101-000000/../..", "20260101-000000/x"):
            with self.subTest(run_id=run_id), self.assertRaises(CommandError):
                call_command("media_cleanup", purge=run_id, stdout=StringIO())
