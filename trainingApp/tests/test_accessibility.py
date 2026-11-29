"""
Accesibilidad de las páginas: idioma del documento, título propio por página y un único <main>.
"""

import re

from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from trainingApp.models import Choice

from .factories import (
    PASSWORD,
    make_course,
    make_group,
    make_trainee,
    make_training,
    questions_of,
    simple_static_storage,
)


def page_title(response):
    return (
        re.search(r"<title>(.*?)</title>", response.content.decode(), re.DOTALL)
        .group(1)
        .strip()
    )


@simple_static_storage
class DocumentLanguageTests(TestCase):
    def test_html_lang_follows_the_active_language(self):
        for language in ("en", "es"):
            with self.subTest(language=language):
                response = self.client.get(f"/{language}/")
                self.assertContains(response, f'<html lang="{language}">')

    def test_skip_link_points_to_the_only_main(self):
        response = self.client.get("/es/")
        html = response.content.decode()
        self.assertContains(response, 'href="#contenido"')
        self.assertContains(response, "Saltar al contenido principal")
        self.assertEqual(html.count("<main"), 1)
        self.assertIn('<main id="contenido"', html)

    def test_pages_without_session_have_their_own_title(self):
        self.assertEqual(page_title(self.client.get("/en/")), "Home · sonoTrainings")
        self.assertEqual(
            page_title(self.client.get("/es/userApp/signin/")),
            "Acceder · sonoTrainings",
        )


@simple_static_storage
class TrainingPageTitleTests(TestCase):
    def setUp(self):
        group = make_group()
        make_trainee("ana", group)
        self.training = make_training("Ruido", questions_per_block=8)
        self.course = make_course("Sonification 101", [self.training], groups=[group])
        self.client.login(username="ana", password=PASSWORD)

    def url(self, language, name, *args):
        with translation.override(language):
            return reverse(f"trainingApp:{name}", args=args)

    def test_logged_in_pages_render_and_title_the_block_list(self):
        response = self.client.get(
            self.url("en", "block_deploy_list", self.course.id, self.training.id)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(page_title(response), "Blocks · Ruido · sonoTrainings")
        self.assertEqual(response.content.decode().count("<main"), 1)

    def test_question_title_says_which_question_of_how_many(self):
        questions = questions_of(self.training)
        block_id = questions[0].block_id
        self.client.get(
            self.url("en", "block_deploy_list", self.course.id, self.training.id)
        )
        for question in questions[:2]:
            right = Choice.objects.get(deploy=question, correctChoice=True)
            self.client.post(
                self.url("en", "forms", self.course.id, self.training.id, block_id),
                {"selectedChoice": right.id},
            )

        title_en = page_title(
            self.client.get(
                self.url("en", "forms", self.course.id, self.training.id, block_id)
            )
        )
        title_es = page_title(
            self.client.get(
                self.url("es", "forms", self.course.id, self.training.id, block_id)
            )
        )
        self.assertEqual(title_en, "Question 3 of 8 · Ruido B1 · sonoTrainings")
        self.assertEqual(title_es, "Pregunta 3 de 8 · Ruido B1 · sonoTrainings")

    def test_title_is_not_repeated_inside_the_page(self):
        response = self.client.get(self.url("en", "tutorial"))
        # El bloque title no debe imprimirse también dentro del contenido
        before_h1 = response.content.decode().split("<main", 1)[1].split("<h1", 1)[0]
        self.assertNotIn("Tutorial", re.sub(r"<[^>]+>", " ", before_h1))
        self.assertEqual(page_title(response), "Tutorial · sonoTrainings")


@simple_static_storage
class QuestionPageTests(TestCase):
    def setUp(self):
        # Un pedido a /es/ deja el español activo en el hilo y afectaría a los tests siguientes
        self.addCleanup(translation.deactivate)
        group = make_group()
        make_trainee("ana", group)
        self.training = make_training("Ruido", questions_per_block=2)
        self.course = make_course("Sonification 101", [self.training], groups=[group])
        self.question = questions_of(self.training)[0]
        self.client.login(username="ana", password=PASSWORD)

    def question_page(self, language="en"):
        with translation.override(language):
            list_url = reverse(
                "trainingApp:block_deploy_list", args=(self.course.id, self.training.id)
            )
            url = reverse(
                "trainingApp:forms",
                args=(self.course.id, self.training.id, self.question.block_id),
            )
        self.client.get(list_url)
        return self.client.get(url).content.decode()

    def test_choices_are_native_radios_without_a_fake_radio_wrapper(self):
        html = self.question_page()
        self.assertNotIn('role="radio"', html)
        self.assertNotIn("aria-checked", html)
        self.assertEqual(
            len(re.findall(r'<input[^>]*type="radio"', html)),
            Choice.objects.filter(deploy=self.question).count(),
        )

    def test_progress_text_is_one_translated_sentence(self):
        self.assertIn("Pregunta 1 de 2", self.question_page("es"))

    def test_audio_has_a_translated_accessible_name(self):
        self.question.deploy_sound = "trainingApp/sound/tono.mp3"
        self.question.save()
        self.assertIn('aria-label="Question audio"', self.question_page("en"))
        self.assertIn('aria-label="Audio de la pregunta"', self.question_page("es"))

    def test_image_alt_uses_its_description_not_the_question(self):
        self.question.deploy_image = "trainingApp/images/grafico.png"
        self.question.save()
        self.assertIn('alt="Imagen de la pregunta"', self.question_page("es"))

        self.question.image_description_en = "Rising line with a peak"
        self.question.save()
        html = self.question_page("en")
        self.assertIn('alt="Rising line with a peak"', html)
        self.assertNotIn(f'alt="{self.question.question}"', html)


@simple_static_storage
class CourseDetailStartLinkTests(TestCase):
    def test_start_links_are_real_links_with_the_name_escaped(self):
        group = make_group()
        make_trainee("ana", group)
        training = make_training("<b>Ruido</b>")
        course = make_course("Course", [training], groups=[group])
        self.client.login(username="ana", password=PASSWORD)

        html = self.client.get(
            reverse("trainingApp:course_detail", args=(course.id,))
        ).content.decode()

        start_url = reverse(
            "trainingApp:block_deploy_list", args=(course.id, training.id)
        )
        self.assertIn(
            f'href="{start_url}" class="btn-start-training js-confirm-start"', html
        )
        self.assertIn('data-training-name="&lt;b&gt;Ruido&lt;/b&gt;"', html)
        self.assertNotIn("javascript:void", html)


@simple_static_storage
class ThemeTests(TestCase):
    def test_theme_is_applied_before_the_page_renders(self):
        html = self.client.get("/en/").content.decode()
        body = html.split("<body", 1)[1]
        # El script del tema es lo primero dentro del <body>, antes del navbar
        self.assertLess(body.index("prefers-color-scheme"), body.index("<nav"))


@simple_static_storage
class TutorialStylesTests(TestCase):
    def test_styles_load_in_the_head_not_after_the_content(self):
        html = self.client.get("/en/trainingApp/tutorial/").content.decode()
        head, body = html.split("</head>", 1)
        # Con el CSS dentro del contenido, el navegador mostraba los modales de ejemplo un instante
        self.assertIn("trainingApp/style/tutorial.css", head)
        self.assertNotIn("<style", body)

    def test_example_images_and_sounds_are_static_files_that_exist(self):
        from django.contrib.staticfiles import finders

        html = self.client.get("/en/trainingApp/tutorial/").content.decode()
        self.assertNotIn("/media/", html)
        paths = set(re.findall(r"/static/(trainingApp/tutorial/[\w./-]+)", html))
        self.assertEqual(len(paths), 12)  # 6 gráficos y 6 sonidos
        for path in paths:
            self.assertIsNotNone(finders.find(path), path)
