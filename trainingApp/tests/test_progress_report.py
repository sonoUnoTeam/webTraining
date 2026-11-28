from datetime import timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from trainingApp import rules
from trainingApp.models import TraineeTraining
from trainingApp.progress_report import (
    attempt_number_subquery,
    course_progress_dataset,
    training_progress_dataset,
)
from trainingApp.tests.factories import (
    PASSWORD,
    make_attempt,
    make_course,
    make_group,
    make_trainee,
    make_training,
    simple_static_storage,
)
from userApp.models import Trainee

PASSED = TraineeTraining.StateTraineeTraining.PASSED
FAILED = TraineeTraining.StateTraineeTraining.FAILED
IN_PROGRESS = TraineeTraining.StateTraineeTraining.IN_PROGRESS


class ProgressReportTestCase(TestCase):
    def setUp(self):
        self.group = make_group()
        self.t1 = make_training("T1")
        self.t2 = make_training("T2")
        self.exam = make_training("Exam", attempts_allowed=1)
        self.course = make_course(
            "Course A", [self.t1, self.t2], groups=[self.group], final_exam=self.exam
        )
        self.trainee = make_trainee("ana", self.group)

    def course_rows(self, *trainees):
        trainees = trainees or (self.trainee,)
        dataset = course_progress_dataset(
            Trainee.objects.filter(pk__in=[t.pk for t in trainees])
        )
        return dataset.dict

    def course_row(self, course=None):
        course = course or self.course
        return next(r for r in self.course_rows() if r["Course"] == course.name_course)


class CourseProgressTests(ProgressReportTestCase):
    def test_assigned_course_without_attempts_is_not_started(self):
        row = self.course_row()
        self.assertEqual(row["Username"], "ana")
        self.assertEqual(row["Email"], "ana@example.com")
        self.assertEqual(row["Sees the course"], "Yes")
        self.assertEqual(row["Progress status"], "Not started")
        self.assertEqual(row["Progress (%)"], 0)
        self.assertEqual(row["Next step"], "T1")
        self.assertEqual(row["Final exam status"], "Locked: trainings pending")
        self.assertEqual(row["Attempts"], 0)
        self.assertEqual(row["Last activity"], "")

    def test_partial_progress(self):
        attempt = make_attempt(
            self.trainee, self.course, self.t1, state=PASSED, score=80
        )
        attempt.time_spent = timedelta(minutes=3, seconds=30)
        attempt.save()
        row = self.course_row()
        self.assertEqual(row["Progress status"], "In progress")
        # 1 de 3 pasos (dos trainings + examen final)
        self.assertEqual(row["Progress (%)"], 33.3)
        self.assertEqual(row["Trainings done"], 1)
        self.assertEqual(row["Trainings in the course"], 2)
        self.assertEqual(row["Trainings passed"], 1)
        self.assertEqual(row["Trainings failed"], 0)
        self.assertEqual(row["Average of best scores (%)"], 80.0)
        self.assertEqual(row["Next step"], "T2")
        self.assertEqual(row["Time spent (min)"], 3.5)
        self.assertEqual(row["Days since last activity"], 0)

    def test_failed_training_counts_as_done_but_not_passed(self):
        make_attempt(self.trainee, self.course, self.t1, state=FAILED, score=40)
        row = self.course_row()
        self.assertEqual(row["Trainings done"], 1)
        self.assertEqual(row["Trainings passed"], 0)
        self.assertEqual(row["Trainings failed"], 1)
        self.assertEqual(row["Next step"], "T2")

    def test_final_exam_passed_completes_the_course(self):
        make_attempt(self.trainee, self.course, self.t1, state=PASSED, score=80)
        make_attempt(self.trainee, self.course, self.t2, state=PASSED, score=90)
        make_attempt(self.trainee, self.course, self.exam, state=PASSED, score=75)
        row = self.course_row()
        self.assertEqual(row["Progress status"], "Completed")
        self.assertEqual(row["Progress (%)"], 100)
        self.assertEqual(row["Final exam status"], "Passed")
        self.assertEqual(row["Final exam best score (%)"], 75.0)
        self.assertEqual(row["Final exam attempts used"], "1/1")
        self.assertEqual(row["Next step"], "")

    def test_final_exam_failed_without_attempts_left(self):
        make_attempt(self.trainee, self.course, self.t1, state=PASSED, score=80)
        make_attempt(self.trainee, self.course, self.t2, state=FAILED, score=30)
        make_attempt(self.trainee, self.course, self.t2, state=PASSED, score=90)
        make_attempt(self.trainee, self.course, self.exam, state=FAILED, score=20)
        row = self.course_row()
        # T2 se aprobó en el segundo intento: cuenta como aprobado, no como desaprobado
        self.assertEqual(row["Trainings passed"], 2)
        self.assertEqual(row["Trainings failed"], 0)
        self.assertEqual(row["Progress status"], "Failed")
        self.assertEqual(row["Final exam status"], "Not passed (no attempts left)")
        self.assertEqual(row["Next step"], "")

    def test_course_without_final_exam_is_completed_when_all_trainings_are_done(self):
        # TraineeCourse nunca pasa a "Completed" en estos cursos: el reporte lo calcula
        course = make_course("Course B", [self.t1], groups=[self.group])
        make_attempt(self.trainee, course, self.t1, state=PASSED, score=80)
        row = self.course_row(course)
        self.assertEqual(row["Progress status"], "Completed")
        self.assertEqual(row["Final exam status"], "No final exam")
        self.assertEqual(row["Average required for the final exam (%)"], "")

    def test_final_exam_status_matches_the_rules(self):
        scenarios = {
            "pending": [(self.t1, 90)],
            "below average": [(self.t1, 50), (self.t2, 60)],
            "available": [(self.t1, 70), (self.t2, 80)],
        }
        for name, attempts in scenarios.items():
            with self.subTest(name):
                trainee = make_trainee(f"user-{name.replace(' ', '-')}", self.group)
                for training, score in attempts:
                    make_attempt(trainee, self.course, training, score=score)
                row = next(
                    r
                    for r in self.course_rows(trainee)
                    if r["Course"] == self.course.name_course
                )
                self.assertEqual(
                    row["Final exam status"] == "Available",
                    rules.final_exam_unlocked(trainee, self.course),
                )
        self.assertEqual(
            row["Final exam status"], "Available"
        )  # el último escenario se habilita

    def test_course_no_longer_assigned_appears_with_its_attempts(self):
        other = make_course("Old course", [self.t1])
        make_attempt(self.trainee, other, self.t1, state=PASSED, score=100)
        row = self.course_row(other)
        self.assertEqual(row["Sees the course"], "No")
        self.assertEqual(row["Progress status"], "Completed")

    def test_trainee_without_courses_still_has_a_row(self):
        lonely = make_trainee("bob", make_group("Empty"))
        rows = self.course_rows(lonely)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Progress status"], "No courses")
        self.assertEqual(rows[0]["Course"], "")

    def test_texts_written_by_trainees_are_not_formulas(self):
        self.trainee.occupation = "=HYPERLINK(1)"
        self.trainee.save()
        self.assertEqual(self.course_row()["Occupation"], "'=HYPERLINK(1)")

    def test_queries_do_not_grow_with_trainees(self):
        def count_queries(trainees):
            with CaptureQueriesContext(connection) as context:
                course_progress_dataset(Trainee.objects.filter(pk__in=trainees))
            return len(context)

        make_attempt(self.trainee, self.course, self.t1, score=50)
        few = count_queries([self.trainee.pk])
        others = [make_trainee(f"u{i}", self.group) for i in range(5)]
        for trainee in others:
            make_attempt(trainee, self.course, self.t1, score=50)
        many = count_queries([self.trainee.pk] + [t.pk for t in others])
        self.assertEqual(few, many)


class TrainingProgressTests(ProgressReportTestCase):
    def test_one_row_per_training_and_final_exam(self):
        make_attempt(self.trainee, self.course, self.t1, state=FAILED, score=40)
        make_attempt(self.trainee, self.course, self.t1, state=PASSED, score=85)
        make_attempt(self.trainee, self.course, self.t2, state=IN_PROGRESS)
        rows = training_progress_dataset(
            Trainee.objects.filter(pk=self.trainee.pk)
        ).dict
        self.assertEqual(
            [(r["Position"], r["Training"]) for r in rows],
            [(1, "T1"), (2, "T2"), ("Final exam", "Exam")],
        )
        t1, t2, exam = rows
        self.assertEqual(t1["Result"], "Passed")
        self.assertEqual(t1["Attempts used"], 2)
        self.assertEqual(t1["Attempts allowed"], 2)
        self.assertEqual(t1["Best score (%)"], 85.0)
        self.assertEqual(t1["Last score (%)"], 85.0)
        self.assertEqual(t1["Passing score (%)"], 70.0)
        self.assertEqual(t2["Result"], "In progress")
        self.assertEqual(t2["Attempts used"], 0)
        self.assertEqual(exam["Result"], "Not started")
        self.assertEqual(exam["Attempts allowed"], 1)

    def test_training_removed_from_the_course_keeps_its_attempts(self):
        removed = make_training("Removed")
        make_attempt(self.trainee, self.course, removed, state=PASSED, score=90)
        rows = training_progress_dataset(
            Trainee.objects.filter(pk=self.trainee.pk)
        ).dict
        self.assertEqual(rows[-1]["Training"], "Removed")
        self.assertEqual(rows[-1]["Position"], "Not in the course anymore")


class AttemptNumberTests(ProgressReportTestCase):
    def test_attempt_number_follows_the_start_date(self):
        first = make_attempt(self.trainee, self.course, self.t1, score=40)
        second = make_attempt(self.trainee, self.course, self.t1, score=90)
        second.pub_date = first.pub_date + timedelta(hours=1)
        second.save()
        make_attempt(self.trainee, self.course, self.t2, score=10)
        queryset = TraineeTraining.objects.annotate(
            attempt_number=attempt_number_subquery()
        ).order_by("pk")
        self.assertEqual([a.attempt_number for a in queryset], [1, 2, 1])


@simple_static_storage
class AdminListTests(ProgressReportTestCase):
    def setUp(self):
        super().setUp()
        make_attempt(self.trainee, self.course, self.t1, state=PASSED, score=80)
        self.client.force_login(
            User.objects.create_superuser("admin", "admin@example.com", PASSWORD)
        )

    def test_attempts_list_shows_attempt_number(self):
        response = self.client.get(
            reverse("admin:trainingApp_traineetraining_changelist")
        )
        self.assertContains(response, "Attempt no.")

    def test_action_bar_styles_are_loaded(self):
        # Opciones legibles en modo oscuro (trainingApp/static/trainingApp/admin/admin.css)
        response = self.client.get(reverse("admin:userApp_trainee_changelist"))
        self.assertContains(response, "trainingApp/admin/admin.css")

    def test_trainee_list_has_no_export_actions(self):
        # Las descargas están en la sección Exportaciones
        response = self.client.get(reverse("admin:userApp_trainee_changelist"))
        self.assertNotContains(response, "export_course_progress")
