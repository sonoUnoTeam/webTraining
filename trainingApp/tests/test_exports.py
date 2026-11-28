import io
from datetime import date, timedelta

import openpyxl
from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from trainingApp.exports import (
    Filters,
    answers_dataset,
    attempts_dataset,
    one_month_before,
)
from trainingApp.models import Comment, TraineeTraining
from trainingApp.tests.factories import (
    PASSWORD,
    make_attempt,
    make_course,
    make_group,
    make_trainee,
    make_training,
    questions_of,
    record_answer,
    simple_static_storage,
)
from userApp.models import Trainee

PASSED = TraineeTraining.StateTraineeTraining.PASSED


class ExportsDataTestCase(TestCase):
    def setUp(self):
        self.group_a = make_group("Group A")
        self.group_b = make_group("Group B")
        self.t1 = make_training("T1")
        self.course = make_course("Course A", [self.t1], groups=[self.group_a])
        self.other_course = make_course("Course B", [self.t1], groups=[self.group_b])
        self.ana = make_trainee("ana", self.group_a)
        self.bob = make_trainee("bob", self.group_b)
        self.ana_attempt = make_attempt(
            self.ana, self.course, self.t1, state=PASSED, score=100
        )
        self.bob_attempt = make_attempt(self.bob, self.other_course, self.t1, score=50)
        for question in questions_of(self.t1):
            record_answer(self.ana_attempt, question, True)
            record_answer(self.bob_attempt, question, False)
        Comment.objects.create(
            training=self.t1, trainee=self.ana, stars=4, pub_date=timezone.now()
        )


class ExportDatasetsTests(ExportsDataTestCase):
    def test_attempts_filtered_by_group(self):
        rows = attempts_dataset(Filters(group=self.group_a)).dict
        self.assertEqual([r["Username"] for r in rows], ["ana"])
        self.assertEqual(rows[0]["Attempt no."], 1)
        self.assertEqual(rows[0]["Score (%)"], 100.0)
        self.assertEqual(rows[0]["Result"], "Passed")

    def test_attempts_filtered_by_dates(self):
        old = timezone.now() - timedelta(days=30)
        TraineeTraining.objects.filter(pk=self.bob_attempt.pk).update(pub_date=old)
        today = timezone.localdate()
        rows = attempts_dataset(Filters(date_from=today, date_to=today)).dict
        self.assertEqual([r["Username"] for r in rows], ["ana"])
        rows = attempts_dataset(Filters(date_to=today - timedelta(days=1))).dict
        self.assertEqual([r["Username"] for r in rows], ["bob"])

    def test_answers_one_row_per_answer(self):
        rows = answers_dataset(Filters(course=self.course)).dict
        questions = questions_of(self.t1)
        self.assertEqual(len(rows), len(questions))
        self.assertEqual(rows[0]["Username"], "ana")
        self.assertEqual(rows[0]["Question ID"], questions[0].id)
        self.assertEqual(rows[0]["Selected option"], "right")
        self.assertEqual(rows[0]["Correct"], "Yes")
        self.assertEqual(rows[0]["Attempt no."], 1)


@simple_static_storage
class ExportsPageTests(ExportsDataTestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("admin_exports")

    def login_superuser(self):
        self.client.force_login(
            User.objects.create_superuser("admin", "admin@example.com", PASSWORD)
        )

    def test_page_lists_every_export_with_counts(self):
        self.login_superuser()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        for title in (
            "Progress by course",
            "Progress by training",
            "Training attempts",
            "Answers",
            "Feedback surveys",
        ):
            with self.subTest(title):
                self.assertContains(response, title)
        counts = {c["export"].key: c["count"] for c in response.context["cards"]}
        # Todos los trainees (el superusuario también tiene el suyo)
        self.assertEqual(counts["course-progress"], Trainee.objects.count())
        self.assertEqual(counts["attempts"], 2)
        self.assertEqual(counts["surveys"], 1)

        response = self.client.get(self.url, {"group": self.group_b.pk})
        counts = {c["export"].key: c["count"] for c in response.context["cards"]}
        self.assertEqual(counts["course-progress"], 1)
        self.assertEqual(counts["surveys"], 0)

    def test_dates_default_to_the_last_month(self):
        self.login_superuser()
        old = timezone.now() - timedelta(days=40)
        TraineeTraining.objects.filter(pk=self.bob_attempt.pk).update(pub_date=old)
        today = timezone.localdate()

        response = self.client.get(self.url)
        form = response.context["form"]
        self.assertEqual(form["date_from"].value(), one_month_before(today))
        self.assertEqual(form["date_to"].value(), today)
        self.assertContains(response, f'value="{today.isoformat()}"')
        counts = {c["export"].key: c["count"] for c in response.context["cards"]}
        self.assertEqual(counts["attempts"], 1)

        # Con las fechas vacías se exporta todo el historial
        response = self.client.get(
            self.url, {"date_from": "", "date_to": "", "file_format": "xlsx"}
        )
        counts = {c["export"].key: c["count"] for c in response.context["cards"]}
        self.assertEqual(counts["attempts"], 2)

    def test_one_month_before_handles_month_ends(self):
        self.assertEqual(one_month_before(date(2026, 11, 28)), date(2026, 10, 28))
        self.assertEqual(one_month_before(date(2026, 3, 31)), date(2026, 2, 28))
        self.assertEqual(one_month_before(date(2026, 1, 15)), date(2025, 12, 15))

    def test_sidebar_has_the_exports_section(self):
        self.login_superuser()
        response = self.client.get(reverse("admin:index"))
        self.assertContains(response, self.url)

    def test_download_every_export(self):
        self.login_superuser()
        for key in (
            "course-progress",
            "training-progress",
            "attempts",
            "answers",
            "surveys",
        ):
            for file_format in ("csv", "xlsx"):
                with self.subTest(key=key, file_format=file_format):
                    response = self.client.get(
                        self.url, {"export": key, "file_format": file_format}
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(f'filename="{key}-', response["Content-Disposition"])
                    self.assertTrue(
                        response["Content-Disposition"].endswith(f'.{file_format}"')
                    )
        response = self.client.get(
            self.url, {"export": "attempts", "file_format": "xlsx"}
        )
        sheet = openpyxl.load_workbook(io.BytesIO(response.content)).active
        self.assertEqual(sheet.cell(row=1, column=1).value, "Username")

    def test_course_filter_limits_progress_rows_to_that_course(self):
        self.login_superuser()
        response = self.client.get(
            self.url,
            {
                "export": "course-progress",
                "file_format": "csv",
                "course": self.course.pk,
            },
        )
        content = response.content.decode("utf-8-sig")
        self.assertIn("Course A", content)
        self.assertNotIn("Course B", content)
        self.assertNotIn("bob", content)

    def test_invalid_date_range_shows_the_error_and_does_not_download(self):
        self.login_superuser()
        response = self.client.get(
            self.url,
            {
                "export": "attempts",
                "file_format": "csv",
                "date_from": "2026-05-10",
                "date_to": "2026-05-01",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Content-Disposition", response)
        self.assertContains(response, "The end date must be after the start date.")

    def test_only_exports_the_user_can_see(self):
        staff = User.objects.create_user("staff", password=PASSWORD, is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_comment"))
        self.client.force_login(staff)
        response = self.client.get(self.url)
        self.assertEqual(
            [c["export"].key for c in response.context["cards"]], ["surveys"]
        )
        # Una exportación sin permiso no se descarga aunque se pida por URL
        response = self.client.get(
            self.url, {"export": "attempts", "file_format": "csv"}
        )
        self.assertNotIn("Content-Disposition", response)

    def test_content_editor_has_no_access(self):
        editor = User.objects.create_user("editor", password=PASSWORD, is_staff=True)
        editor.groups.add(Group.objects.get(name="Content editor"))
        self.client.force_login(editor)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        response = self.client.get(reverse("admin:index"))
        self.assertNotContains(response, self.url)

    def test_requires_staff_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
