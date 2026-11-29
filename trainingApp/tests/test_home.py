"""Página principal: accesos según haya sesión o no y tarjeta para continuar el curso empezado."""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from trainingApp import rules
from trainingApp.models import TraineeCourse, TraineeTraining

from .factories import (
    PASSWORD,
    make_attempt,
    make_course,
    make_group,
    make_trainee,
    make_training,
    simple_static_storage,
)

PASSED = TraineeTraining.StateTraineeTraining.PASSED
IN_PROGRESS = TraineeTraining.StateTraineeTraining.IN_PROGRESS


class CourseToResumeTests(TestCase):
    def setUp(self):
        self.group = make_group()
        self.trainee = make_trainee("ana", self.group)
        self.first, self.second = make_training("A"), make_training("B")

    def test_none_without_attempts(self):
        make_course("Course", [self.first], groups=[self.group])
        self.assertIsNone(rules.course_to_resume(self.trainee))

    def test_picks_the_course_with_the_latest_attempt(self):
        old = make_course("Old", [self.first], groups=[self.group])
        recent = make_course("Recent", [self.second], groups=[self.group])
        old_attempt = make_attempt(self.trainee, old, self.first)
        recent_attempt = make_attempt(self.trainee, recent, self.second)
        TraineeTraining.objects.filter(pk=old_attempt.pk).update(
            pub_date=recent_attempt.pub_date + timedelta(hours=1)
        )

        self.assertEqual(rules.course_to_resume(self.trainee).course, old)

    def test_skips_finished_runs_and_courses_no_longer_visible(self):
        finished = make_course("Finished", [self.first], groups=[self.group])
        hidden = make_course("Hidden", [self.second], groups=[make_group("Other")])
        make_attempt(self.trainee, finished, self.first, state=PASSED, score=100)
        TraineeCourse.objects.filter(course=finished).update(
            state=TraineeCourse.StateTraineeCourse.Completed
        )
        make_attempt(self.trainee, hidden, self.second, state=IN_PROGRESS)

        self.assertIsNone(rules.course_to_resume(self.trainee))

    def test_trainings_completed_counts_finished_attempts_once(self):
        course = make_course("Course", [self.first, self.second], groups=[self.group])
        make_attempt(self.trainee, course, self.first)
        make_attempt(self.trainee, course, self.first, state=PASSED, score=100)
        make_attempt(self.trainee, course, self.second, state=IN_PROGRESS)

        trainee_course = rules.current_trainee_course(self.trainee, course)
        self.assertEqual(rules.trainings_completed(trainee_course), (1, 2))


@simple_static_storage
class HomePageTests(TestCase):
    def setUp(self):
        # Un pedido a /es/ deja el español activo en el hilo y afectaría a los tests siguientes
        self.addCleanup(translation.deactivate)

    def url(self, language, name, *args):
        with translation.override(language):
            return reverse(name, args=args)

    def test_without_session_offers_register_login_and_tutorial(self):
        for language, labels in (
            ("en", ("View tutorial", "Register", "Login")),
            ("es", ("Ver tutorial", "Registrarse", "Acceder")),
        ):
            with self.subTest(language=language):
                response = self.client.get(f"/{language}/")
                for name in (
                    "trainingApp:tutorial",
                    "userApp:signup",
                    "userApp:signin",
                ):
                    self.assertContains(response, f'href="{self.url(language, name)}"')
                for label in labels:
                    self.assertContains(response, label)
                self.assertNotContains(response, 'id="resume-heading"')

    def test_with_session_links_to_trainings_and_hides_signup(self):
        make_trainee("ana", make_group())
        self.client.login(username="ana", password=PASSWORD)

        response = self.client.get("/en/")

        self.assertContains(
            response, f'href="{self.url("en", "trainingApp:course_list")}"'
        )
        self.assertContains(
            response, f'href="{self.url("en", "trainingApp:tutorial")}"'
        )
        self.assertNotContains(response, f'href="{self.url("en", "userApp:signup")}"')
        self.assertNotContains(response, 'id="resume-heading"')

    def test_shows_the_course_to_resume_with_its_progress(self):
        group = make_group()
        trainee = make_trainee("ana", group)
        first, second = make_training("A"), make_training("B")
        course = make_course("Sonification 101", [first, second], groups=[group])
        make_attempt(trainee, course, first, state=PASSED, score=100)
        self.client.login(username="ana", password=PASSWORD)

        response = self.client.get("/es/")

        self.assertContains(response, "Continúa donde lo dejaste")
        self.assertContains(response, "Sonification 101")
        self.assertContains(response, "1 de 2 trainings completados")
        self.assertContains(response, 'aria-valuenow="50"')
        self.assertContains(
            response, f'href="{self.url("es", "trainingApp:course_detail", course.id)}"'
        )

    def test_user_without_trainee_profile_sees_the_page(self):
        User.objects.create_user(username="admin", password=PASSWORD)
        self.client.login(username="admin", password=PASSWORD)

        self.assertEqual(self.client.get("/en/").status_code, 200)
