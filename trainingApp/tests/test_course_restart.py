"""
Reinicio de un curso desde el admin (vueltas del curso).

Un admin reinicia el curso a un trainee: la vuelta activa queda archivada con sus intentos
(historial, exportaciones) y el trainee empieza una vuelta nueva desde cero, con las mismas
reglas de secuencia, intentos y examen final que la primera vez.

Curso usado: T1 (2 intentos) → T2 (2 intentos) → Examen final (1 intento); umbrales de 70 %.
"""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from trainingApp import rules
from trainingApp.exports import Filters, answers_dataset, attempts_dataset
from trainingApp.models import TraineeCourse, TraineeTraining
from trainingApp.progress_report import course_progress_dataset
from userApp.models import Trainee

from .factories import (
    PASSWORD,
    answer_training,
    make_attempt,
    make_course,
    make_group,
    make_trainee,
    make_training,
    questions_of,
    record_answer,
    simple_static_storage,
)

TT = TraineeTraining.StateTraineeTraining
TC = TraineeCourse.StateTraineeCourse


class RestartFixtureMixin:
    def setUp(self):
        self.group = make_group()
        self.trainee = make_trainee("ana", self.group)
        self.t1 = make_training("T1", blocks=1, questions_per_block=2)
        self.t2 = make_training("T2", blocks=1, questions_per_block=2)
        self.exam = make_training("Exam", attempts_allowed=1)
        self.course = make_course(
            "Sonification 101",
            [self.t1, self.t2],
            groups=[self.group],
            final_exam=self.exam,
        )

    def url(self, name, *args):
        return reverse(f"trainingApp:{name}", args=args)

    def runs(self):
        return TraineeCourse.objects.filter(
            trainee=self.trainee, course=self.course
        ).order_by("run_number")

    def current_run(self):
        return self.runs().get(is_current=True)

    def finish_course(self, exam_passed):
        """Recorre el curso por HTTP como el trainee y termina el examen final."""
        self.client.login(username="ana", password=PASSWORD)
        answer_training(self.client, self.course, self.t1, True)
        answer_training(self.client, self.course, self.t2, True)
        answer_training(self.client, self.course, self.exam, exam_passed)
        self.client.logout()

    def restart_from_admin(self, *trainee_courses):
        admin_user = User.objects.filter(is_superuser=True).first()
        if admin_user is None:
            admin_user = User.objects.create_superuser(
                "admin", "admin@example.com", PASSWORD
            )
        self.client.force_login(admin_user)
        response = self.client.post(
            reverse("admin:trainingApp_traineecourse_changelist"),
            {
                "action": "restart_courses",
                "_selected_action": [tc.pk for tc in trainee_courses],
            },
            follow=True,
        )
        self.client.logout()
        return response


class RestartCourseRuleTests(RestartFixtureMixin, TestCase):
    def test_current_trainee_course_creates_the_first_run_once(self):
        first = rules.current_trainee_course(self.trainee, self.course)
        again = rules.current_trainee_course(self.trainee, self.course)

        self.assertEqual(first, again)
        self.assertEqual(first.run_number, 1)
        self.assertTrue(first.is_current)

    def test_restart_archives_the_run_and_opens_a_new_one(self):
        attempt = make_attempt(self.trainee, self.course, self.t1, score=100)
        old_run = attempt.trainee_course

        new_run = rules.restart_course(old_run)

        old_run.refresh_from_db()
        self.assertFalse(old_run.is_current)
        self.assertIsNotNone(old_run.archived_date)
        self.assertEqual(new_run.run_number, 2)
        self.assertTrue(new_run.is_current)
        self.assertEqual(new_run.state, TC.Not_Started)
        self.assertFalse(new_run.exam_passed)
        # El intento se conserva en la vuelta archivada pero ya no cuenta para las reglas
        self.assertTrue(TraineeTraining.objects.filter(pk=attempt.pk).exists())
        self.assertFalse(rules.attempts(self.trainee, self.course, self.t1).exists())
        self.assertEqual(
            rules.current_trainee_course(self.trainee, self.course), new_run
        )

    def test_restart_does_nothing_without_attempts_or_on_an_archived_run(self):
        empty_run = rules.current_trainee_course(self.trainee, self.course)
        self.assertIsNone(rules.restart_course(empty_run))

        make_attempt(self.trainee, self.course, self.t1)
        rules.restart_course(empty_run)
        empty_run.refresh_from_db()
        self.assertIsNone(rules.restart_course(empty_run))  # ya archivada
        self.assertEqual(self.runs().count(), 2)

    def test_best_score_is_computed_within_the_run(self):
        old = make_attempt(self.trainee, self.course, self.t1, score=90)
        rules.restart_course(old.trainee_course)

        new = make_attempt(self.trainee, self.course, self.t1)
        new.update_score_and_state()  # sin respuestas: 0 %

        self.assertEqual(new.best_score, 0)  # el 90 de la vuelta anterior no cuenta


@simple_static_storage
class RestartCourseJourneyTests(RestartFixtureMixin, TestCase):
    def test_failed_trainee_can_take_the_course_again_after_an_admin_restart(self):
        self.finish_course(exam_passed=False)
        self.assertEqual(self.current_run().state, TC.Failed)

        # Sin reinicio queda bloqueado: no puede repetir T1 ni el examen
        self.client.login(username="ana", password=PASSWORD)
        response = self.client.get(self.url("course_detail", self.course.id))
        self.assertContains(
            response, "You did not pass the final exam and have no attempts left."
        )
        blocked = self.client.get(
            self.url("block_deploy_list", self.course.id, self.t1.id)
        )
        self.assertRedirects(
            blocked,
            self.url("course_detail", self.course.id),
            fetch_redirect_response=False,
        )
        self.client.logout()

        response = self.restart_from_admin(self.current_run())
        self.assertContains(response, "1 course restarted")

        # Vuelta 2: empieza de cero con las mismas reglas de secuencia
        self.client.login(username="ana", password=PASSWORD)
        response = self.client.get(self.url("course_detail", self.course.id))
        self.assertContains(response, "This is your course run 2.")
        self.assertNotContains(
            response, "You did not pass the final exam and have no attempts left."
        )
        locked = self.client.get(
            self.url("block_deploy_list", self.course.id, self.t2.id)
        )
        self.assertRedirects(
            locked,
            self.url("course_detail", self.course.id),
            fetch_redirect_response=False,
        )
        exam_locked = self.client.get(
            self.url("block_deploy_list", self.course.id, self.exam.id)
        )
        self.assertRedirects(
            exam_locked,
            self.url("course_detail", self.course.id),
            fetch_redirect_response=False,
        )

        answer_training(self.client, self.course, self.t1, True)
        answer_training(self.client, self.course, self.t2, True)
        answer_training(self.client, self.course, self.exam, True)

        old_run, new_run = self.runs()
        self.assertEqual(old_run.state, TC.Failed)
        self.assertFalse(old_run.is_current)
        self.assertEqual(new_run.state, TC.Completed)
        self.assertTrue(new_run.exam_passed)
        # Historial completo: 3 intentos por vuelta
        self.assertEqual(old_run.trainee_trainings.count(), 3)
        self.assertEqual(new_run.trainee_trainings.count(), 3)

    def test_final_exam_row_shows_exhausted_attempts_instead_of_available(self):
        self.finish_course(exam_passed=False)
        self.client.login(username="ana", password=PASSWORD)

        response = self.client.get(self.url("course_detail", self.course.id))

        self.assertTrue(response.context["final_exam_exhausted"])
        self.assertContains(response, "Attempts Exhausted")
        self.assertNotContains(response, "Take Final Exam")

        # Tras el reinicio el examen vuelve a estar bloqueado hasta cumplir los requisitos
        self.client.logout()
        self.restart_from_admin(self.current_run())
        self.client.login(username="ana", password=PASSWORD)
        response = self.client.get(self.url("course_detail", self.course.id))
        self.assertFalse(response.context["final_exam_exhausted"])
        self.assertNotContains(response, "Attempts Exhausted")

    def test_final_exam_with_attempts_left_is_still_available(self):
        self.exam.attempts_allowed = 2
        self.exam.save()
        self.finish_course(exam_passed=False)
        self.client.login(username="ana", password=PASSWORD)

        response = self.client.get(self.url("course_detail", self.course.id))

        self.assertFalse(response.context["final_exam_exhausted"])
        self.assertContains(response, "Take Final Exam")

    def test_completed_trainee_can_be_restarted_too(self):
        self.finish_course(exam_passed=True)
        self.client.login(username="ana", password=PASSWORD)
        response = self.client.get(self.url("course_detail", self.course.id))
        self.assertContains(response, "You have completed this course.")
        self.client.logout()

        self.restart_from_admin(self.current_run())

        self.assertEqual(self.current_run().run_number, 2)
        self.assertEqual(self.current_run().state, TC.Not_Started)
        self.client.login(username="ana", password=PASSWORD)
        response = answer_training(self.client, self.course, self.t1, True)
        self.assertRedirects(
            response,
            self.url("course_detail", self.course.id),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.current_run().state, TC.In_Progress)

    def test_admin_action_skips_runs_that_cannot_be_restarted(self):
        self.finish_course(exam_passed=False)
        old_run = self.current_run()
        self.restart_from_admin(old_run)
        new_run = self.current_run()  # sin intentos todavía

        response = self.restart_from_admin(old_run, new_run)

        self.assertContains(response, "2 rows skipped")
        self.assertEqual(self.runs().count(), 2)

    def test_review_list_shows_attempts_of_every_run(self):
        self.finish_course(exam_passed=False)
        self.restart_from_admin(self.current_run())
        self.client.login(username="ana", password=PASSWORD)
        answer_training(self.client, self.course, self.t1, False)

        response = self.client.get(
            self.url("review_list_tt", self.course.id, self.t1.id)
        )

        attempts = response.context["trainee_training_list"]
        self.assertEqual(
            [(a.run_number, a.item_number) for a in attempts], [(2, 1), (1, 1)]
        )
        self.assertContains(response, "Course run 2")
        self.assertContains(response, "Course run 1")

    def test_a_stale_question_index_does_not_skip_questions(self):
        self.client.login(username="ana", password=PASSWORD)
        block = questions_of(self.t1)[0].block
        session = self.client.session
        session[f"current_deploy_index_{self.course.id}_{self.t1.id}_{block.id}"] = 1
        session.save()

        response = self.client.get(
            self.url("forms", self.course.id, self.t1.id, block.id)
        )

        self.assertEqual(response.context["current_deploy_index"], 0)


class RestartCourseReportsTests(RestartFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        first = make_attempt(self.trainee, self.course, self.t1, state=TT.PASSED)
        make_attempt(self.trainee, self.course, self.t1, score=40)
        rules.restart_course(first.trainee_course)
        make_attempt(self.trainee, self.course, self.t1, score=60)

    def test_exports_keep_every_run_and_number_attempts_within_it(self):
        rows = attempts_dataset(Filters(course=self.course)).dict
        self.assertEqual(
            [(r["Course run"], r["Attempt no."]) for r in rows],
            [(1, 1), (1, 2), (2, 1)],
        )

    def test_answers_export_has_the_course_run(self):
        attempt = rules.attempts(self.trainee, self.course, self.t1).get()
        record_answer(attempt, questions_of(self.t1)[0], True)
        rows = answers_dataset(Filters(course=self.course)).dict
        self.assertEqual([r["Course run"] for r in rows], [2])

    def test_progress_report_only_counts_the_current_run(self):
        row = course_progress_dataset(Trainee.objects.filter(pk=self.trainee.pk)).dict[
            0
        ]
        self.assertEqual(row["Course run"], 2)
        self.assertEqual(row["Attempts"], 1)
        self.assertEqual(row["Trainings passed"], 0)
