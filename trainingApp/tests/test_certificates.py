"""
Certificados: emisión al aprobar el curso con un código único, descarga en PDF, plantillas
(propia del curso, general o incorporada; textos EN/ES; validación, vista previa en el admin) y
relación con los reinicios.

Curso usado: T1 (2 intentos) → Examen final (1 intento); umbrales de 70 %.
"""

import io
import shutil
import tempfile
from unittest import mock

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation
from PIL import Image

from trainingApp import certificates, rules
from trainingApp.models import Certificate, CertificateTemplate, TraineeCourse

from .factories import (
    PASSWORD,
    answer_training,
    make_course,
    make_group,
    make_trainee,
    make_training,
    simple_static_storage,
)


def png_file(name="background.png", size=(60, 40)):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 220, 240)).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


def webp_file(name="signature.webp", size=(60, 40)):
    """WebP con transparencia, como los que descargan muchos navegadores."""
    buffer = io.BytesIO()
    Image.new("RGBA", size, (0, 0, 0, 0)).save(buffer, format="WEBP", lossless=True)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/webp")


def url(name, *args, language="en"):
    with translation.override(language):
        return reverse(f"trainingApp:{name}", args=args)


class CertificateFixtureMixin:
    def setUp(self):
        self.group = make_group()
        self.trainee = make_trainee("ana", self.group)
        self.trainee.user.first_name, self.trainee.user.last_name = "Ana", "Pérez"
        self.trainee.user.save()
        self.t1 = make_training("T1", blocks=1, questions_per_block=2)
        self.exam = make_training("Exam", attempts_allowed=1)
        self.template = CertificateTemplate.objects.create(
            name="SonoUno",
            title_en="Certificate",
            title_es="Certificado",
            body_en="{name} completed {course} on {date}",
            body_es="{name} completó {course} el {date}",
            signer_1_name="Directora",
            signer_1_role="SonoUno",
        )
        self.course = make_course(
            "Sonification 101", [self.t1], groups=[self.group], final_exam=self.exam
        )
        self.course.name_course_es = "Sonificación 101"
        self.course.certificate_template = self.template
        self.course.save()

    def url(self, name, *args, language="en"):
        return url(name, *args, language=language)

    def finish_course(self, exam_passed=True):
        self.client.login(username="ana", password=PASSWORD)
        answer_training(self.client, self.course, self.t1, True)
        answer_training(self.client, self.course, self.exam, exam_passed)

    def download(self, language="en"):
        return self.client.get(
            self.url("certificate_download", self.course.id, language=language)
        )

    def download_values(self, language="en"):
        """Plantilla y valores de las variables con que se dibujó el PDF descargado."""
        with mock.patch.object(
            certificates, "build_pdf", wraps=certificates.build_pdf
        ) as build_pdf:
            self.assertEqual(self.download(language).status_code, 200)
        template, values = build_pdf.call_args.args
        return template, values


@simple_static_storage
class CertificateDownloadTests(CertificateFixtureMixin, TestCase):
    def test_passing_the_course_gives_a_downloadable_pdf(self):
        self.finish_course(exam_passed=True)
        detail = self.client.get(self.url("course_detail", self.course.id))
        self.assertTrue(detail.context["can_download_certificate"])
        # En el aviso de curso completado y en la fila del examen final
        self.assertContains(
            detail, self.url("certificate_download", self.course.id), count=2
        )

        response = self.download()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(
            'attachment; filename="certificate-sonification-101.pdf"',
            response["Content-Disposition"],
        )
        self.assertTrue(response.content.startswith(b"%PDF"))
        certificate = Certificate.objects.get()
        self.assertEqual(certificate.trainee_name, "Ana Pérez")
        self.assertEqual(certificate.course_name_en, "Sonification 101")
        self.assertEqual(certificate.course_name_es, "Sonificación 101")
        self.assertEqual(certificate.template, self.template)
        self.assertEqual(
            certificate.issued_date,
            TraineeCourse.objects.get(trainee=self.trainee).completion_date,
        )

    def test_downloading_again_keeps_the_same_certificate(self):
        self.finish_course(exam_passed=True)
        self.download()
        certificate = Certificate.objects.get()

        self.download()

        self.assertEqual(Certificate.objects.get(), certificate)

    def test_no_certificate_without_passing_the_final_exam(self):
        self.finish_course(exam_passed=False)

        response = self.download()

        self.assertRedirects(
            response,
            self.url("course_detail", self.course.id),
            fetch_redirect_response=False,
        )
        self.assertFalse(Certificate.objects.exists())

    def test_a_course_without_template_uses_the_general_one(self):
        general = CertificateTemplate.objects.get(
            is_default=True
        )  # la crea la migración
        self.course.certificate_template = None
        self.course.save()
        self.finish_course(exam_passed=True)

        detail = self.client.get(self.url("course_detail", self.course.id))
        self.assertTrue(detail.context["can_download_certificate"])
        template, _values = self.download_values()

        self.assertEqual(template, general)
        self.assertEqual(Certificate.objects.get().template, general)

    def test_without_any_template_the_built_in_one_is_used(self):
        CertificateTemplate.objects.all().delete()
        self.finish_course(exam_passed=True)

        template, _values = self.download_values()

        self.assertIsNone(template.pk)
        self.assertEqual(template.title, "Certificate of completion")
        self.assertIsNone(Certificate.objects.get().template)
        with translation.override("es"):
            self.assertEqual(template.title, "Certificado de aprobación")

    def test_deleting_the_template_falls_back_to_the_general_one(self):
        self.finish_course(exam_passed=True)
        self.download()
        self.template.delete()

        template, _values = self.download_values()

        self.assertTrue(template.is_default)

    def test_the_pdf_is_in_the_language_of_the_download(self):
        self.finish_course(exam_passed=True)

        template, values = self.download_values(language="es")
        with translation.override("es"):
            self.assertEqual(template.title, "Certificado")
        self.assertEqual(values["course"], "Sonificación 101")
        # Formato largo de fecha en español: "28 de noviembre de 2026"
        self.assertIn(" de ", values["date"])

        _template, values = self.download_values(language="en")
        self.assertEqual(values["course"], "Sonification 101")
        self.assertNotIn(" de ", values["date"])

    def test_a_missing_course_translation_uses_the_default_language(self):
        self.course.name_course_es = ""
        self.course.save()
        self.finish_course(exam_passed=True)

        _template, values = self.download_values(language="es")

        self.assertEqual(values["course"], "Sonification 101")

    def test_each_certificate_has_a_unique_code_printed_on_the_pdf(self):
        self.finish_course(exam_passed=True)
        with mock.patch.object(
            certificates, "build_pdf", wraps=certificates.build_pdf
        ) as build_pdf:
            self.download()
        certificate = Certificate.objects.get()

        self.assertRegex(certificate.code, r"^[A-HJKMNP-Z2-9]{12}$")
        self.assertEqual(build_pdf.call_args.kwargs["code"], certificate.formatted_code)
        self.assertRegex(certificate.formatted_code, r"^\w{4}-\w{4}-\w{4}$")

    def test_a_deleted_certificate_is_issued_again_with_a_new_code(self):
        self.finish_course(exam_passed=True)
        self.download()
        old = Certificate.objects.get()
        old.delete()

        self.assertEqual(self.download().status_code, 200)

        self.assertNotEqual(Certificate.objects.get().code, old.code)

    def test_a_trainee_outside_the_course_groups_gets_404(self):
        make_trainee("bob", make_group("Other"))
        self.client.login(username="bob", password=PASSWORD)

        self.assertEqual(self.download().status_code, 404)

    def test_anonymous_users_are_sent_to_log_in(self):
        response = self.download()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Certificate.objects.exists())

    def test_restart_keeps_the_issued_certificate(self):
        self.finish_course(exam_passed=True)
        self.download()
        certificate = Certificate.objects.get()

        rules.restart_course(rules.current_trainee_course(self.trainee, self.course))

        # La vuelta nueva todavía no está aprobada: no hay descarga, pero el emitido no se borra
        self.assertEqual(self.download().status_code, 302)
        self.assertTrue(Certificate.objects.filter(pk=certificate.pk).exists())


class CertificateTemplateTests(TestCase):
    def test_unknown_variables_are_rejected_in_any_language(self):
        template = CertificateTemplate(
            name="Bad",
            title_en="Certificate",
            body_en="Congrats {name}",
            body_es="Felicitaciones {nombre} por {course}",
        )
        with self.assertRaises(ValidationError) as error:
            template.full_clean()
        self.assertIn("{nombre}", str(error.exception))

    def test_text_color_must_be_hex(self):
        template = CertificateTemplate.builtin()
        template.name, template.text_color = "Bad color", "blue"
        with self.assertRaises(ValidationError) as error:
            template.full_clean()
        self.assertEqual(list(error.exception.message_dict), ["text_color"])

    def test_only_one_template_is_the_general_one(self):
        previous = CertificateTemplate.objects.get(is_default=True)
        new = CertificateTemplate.objects.create(name="New general", is_default=True)

        previous.refresh_from_db()
        self.assertFalse(previous.is_default)
        self.assertEqual(CertificateTemplate.objects.get(is_default=True), new)

    def test_the_general_template_has_spanish_texts(self):
        general = CertificateTemplate.objects.get(is_default=True)
        with translation.override("es"):
            self.assertEqual(general.title, "Certificado de aprobación")
            self.assertIn("{name}", general.body)

    def test_values_are_escaped_in_the_pdf_text(self):
        text = certificates.fill(
            "Hi {name} & {course}", {"name": "<Ana>", "course": "A&B"}, bold=True
        )
        self.assertEqual(text, "Hi <b>&lt;Ana&gt;</b> &amp; <b>A&amp;B</b>")

    def test_pdf_with_a_very_long_text_is_still_generated(self):
        template = CertificateTemplate(name="Long", body="{name} " * 300)
        pdf = certificates.build_pdf(template, certificates.sample_values())
        self.assertTrue(pdf.startswith(b"%PDF"))


@simple_static_storage
class CertificateAdminTests(TestCase):
    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media_root)
        override.enable()
        self.addCleanup(override.disable)
        self.client.force_login(
            User.objects.create_superuser("admin", "admin@example.com", PASSWORD)
        )

    def test_issued_certificates_have_no_admin_page(self):
        # Se guardan (código y datos del PDF) pero no se administran
        self.assertFalse(admin.site.is_registered(Certificate))

    def test_template_pages_and_pdf_preview_with_images(self):
        template = CertificateTemplate.objects.create(
            name="With images",
            title_en="Certificate",
            body_en="{name}",
            background=png_file(),
            signer_1_name="Firma",
            signer_1_image=png_file("signature.png"),
        )
        self.assertTrue(template.background.name.startswith("certificates/"))

        for page in (
            reverse("admin:trainingApp_certificatetemplate_changelist"),
            reverse("admin:trainingApp_certificatetemplate_add"),
            reverse("admin:trainingApp_certificatetemplate_change", args=[template.pk]),
        ):
            self.assertEqual(self.client.get(page).status_code, 200, page)

        preview = reverse(
            "admin:trainingApp_certificatetemplate_preview", args=[template.pk]
        )
        for query in ("", "?language=es", "?language=xx"):
            response = self.client.get(preview + query)
            self.assertEqual(response.status_code, 200, query)
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertTrue(response.content.startswith(b"%PDF"))

    def test_a_new_template_proposes_the_texts_in_each_language(self):
        response = self.client.get(reverse("admin:trainingApp_certificatetemplate_add"))
        initial = response.context["adminform"].form.initial
        self.assertEqual(initial["title_en"], "Certificate of completion")
        self.assertEqual(initial["title_es"], "Certificado de aprobación")

    def post_template(self, **files):
        """Alta de una plantilla desde el formulario del admin con los textos propuestos."""
        add = reverse("admin:trainingApp_certificatetemplate_add")
        initial = self.client.get(add).context["adminform"].form.initial
        data = {key: value for key, value in initial.items() if value is not None}
        data.update(name="Uploaded", text_color="#1f2937", signer_1_name="Firma")
        data.update(files)
        return self.client.post(add, data)

    def test_a_webp_upload_is_stored_as_png_keeping_transparency(self):
        response = self.post_template(
            signer_1_image=webp_file(), background=webp_file("bg.webp")
        )

        self.assertEqual(response.status_code, 302)
        template = CertificateTemplate.objects.get(name="Uploaded")
        for field_file in (template.signer_1_image, template.background):
            self.assertTrue(field_file.name.endswith(".png"), field_file.name)
            with field_file.open("rb"), Image.open(field_file) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.mode, "RGBA")
        pdf = certificates.build_pdf(template, certificates.sample_values())
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_an_unreadable_image_explains_what_to_do(self):
        broken = SimpleUploadedFile(
            "signature.png", b"not really a png", content_type="image/png"
        )

        response = self.post_template(signer_1_image=broken)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "export it again as PNG")
        self.assertFalse(CertificateTemplate.objects.filter(name="Uploaded").exists())

    def test_other_formats_are_rejected(self):
        gif = io.BytesIO()
        Image.new("RGB", (10, 10)).save(gif, format="GIF")

        response = self.post_template(
            signer_1_image=SimpleUploadedFile("signature.gif", gif.getvalue())
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(CertificateTemplate.objects.filter(name="Uploaded").exists())
