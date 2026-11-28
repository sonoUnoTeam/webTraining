"""
Sección "Exportaciones" del admin (`/admin/exports/`): todas las descargas de datos en una página.

Un formulario de filtros común (grupo, curso, fechas, formato) y una tarjeta por exportación con
la cantidad de filas que trae con esos filtros y su botón de descarga. Cada exportación declara qué
filtros usa y qué permisos pide; la página solo muestra las que el usuario puede descargar.
Los datasets de progreso están en `progress_report.py`; acá los de intentos, respuestas y encuestas.
"""

import calendar
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget

from userApp.models import Trainee

from . import progress_report
from .models import (
    Comment,
    Course,
    TraineeGroup,
    TraineeTraining,
    TrainingQuestionAnswer,
)

GROUP, COURSE, DATES = "group", "course", "dates"


# --- Filtros ---


def one_month_before(day):
    """Mismo día del mes anterior; si no existe (31 de marzo → febrero), el último día de ese mes."""
    year, month = (day.year, day.month - 1) if day.month > 1 else (day.year - 1, 12)
    return day.replace(
        year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1])
    )


class ExportFilterForm(forms.Form):
    group = forms.ModelChoiceField(
        queryset=TraineeGroup.objects.order_by("name_group"),
        required=False,
        label=gettext_lazy("Trainee group"),
        empty_label=gettext_lazy("All groups"),
        widget=UnfoldAdminSelectWidget,
    )
    course = forms.ModelChoiceField(
        queryset=Course.objects.order_by("name_course"),
        required=False,
        label=gettext_lazy("Course"),
        empty_label=gettext_lazy("All courses"),
        widget=UnfoldAdminSelectWidget,
    )
    date_from = forms.DateField(
        required=False,
        label=gettext_lazy("From"),
        widget=UnfoldAdminTextInputWidget(attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        required=False,
        label=gettext_lazy("To"),
        widget=UnfoldAdminTextInputWidget(attrs={"type": "date"}),
    )
    # Opcional: un enlace solo con filtros (p. ej. ?group=3) usa el formato por defecto
    file_format = forms.ChoiceField(
        required=False,
        label=gettext_lazy("File format"),
        widget=UnfoldAdminSelectWidget,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        extensions = list(progress_report.export_formats())
        self.fields["file_format"].choices = [(ext, ext.upper()) for ext in extensions]
        self.fields["file_format"].initial = (
            "xlsx" if "xlsx" in extensions else extensions[0]
        )
        # Al abrir la página: el último mes. Vaciar las fechas trae todo el historial
        today = timezone.localdate()
        self.fields["date_from"].initial = one_month_before(today)
        self.fields["date_to"].initial = today

    def clean(self):
        cleaned_data = super().clean()
        date_from, date_to = cleaned_data.get("date_from"), cleaned_data.get("date_to")
        if date_from and date_to and date_from > date_to:
            self.add_error("date_to", _("The end date must be after the start date."))
        return cleaned_data


@dataclass
class Filters:
    group: TraineeGroup = None
    course: Course = None
    date_from: object = None
    date_to: object = None

    def date_range(self, field):
        """
        Filtro de fechas sobre `field` con límites en hora local. Se evita el lookup `__date`, que en
        MariaDB con USE_TZ necesita las tablas de zonas horarias cargadas.
        """
        query = Q()
        if self.date_from:
            start = timezone.make_aware(datetime.combine(self.date_from, time.min))
            query &= Q(**{f"{field}__gte": start})
        if self.date_to:
            end = timezone.make_aware(
                datetime.combine(self.date_to + timedelta(days=1), time.min)
            )
            query &= Q(**{f"{field}__lt": end})
        return query


def course_trainings_query(course, field):
    """Trainings del curso, incluido el examen final (para filtrar por curso donde no hay FK al curso)."""
    query = Q(**{f"{field}__courses": course})
    if course.final_exam_id:
        query |= Q(**{field: course.final_exam_id})
    return query


# --- Querysets por exportación ---


def trainees_queryset(filters):
    trainees = Trainee.objects.all()
    if filters.group:
        trainees = trainees.filter(groups=filters.group)
    if filters.course:
        # Los que ven el curso por sus grupos o tienen intentos en él
        trainees = trainees.filter(
            Q(groups__courses=filters.course)
            | Q(traineetraining__course=filters.course)
        )
    return trainees.distinct()


def attempts_queryset(filters):
    attempts = TraineeTraining.objects.filter(filters.date_range("pub_date"))
    if filters.group:
        attempts = attempts.filter(trainee__groups=filters.group)
    if filters.course:
        attempts = attempts.filter(course=filters.course)
    return attempts


def answers_queryset(filters):
    prefix = "block_answer__trainee_Training"
    answers = TrainingQuestionAnswer.objects.filter(
        filters.date_range(f"{prefix}__pub_date")
    )
    if filters.group:
        answers = answers.filter(**{f"{prefix}__trainee__groups": filters.group})
    if filters.course:
        answers = answers.filter(**{f"{prefix}__course": filters.course})
    return answers


def surveys_queryset(filters):
    surveys = Comment.objects.filter(filters.date_range("pub_date"))
    if filters.group:
        surveys = surveys.filter(trainee__groups=filters.group)
    if filters.course:
        surveys = surveys.filter(
            course_trainings_query(filters.course, "training")
        ).distinct()
    return surveys


# --- Datasets ---


def attempts_dataset(filters):
    attempts = (
        attempts_queryset(filters)
        .select_related("trainee__user", "course", "training", "trainee_course")
        .annotate(attempt_number=progress_report.attempt_number_subquery())
        .order_by(
            "trainee__user__username",
            "course__name_course",
            "trainee_course__run_number",
            "pub_date",
            "id",
        )
    )
    columns = [
        ("username", _("Username")),
        ("full_name", _("Full name")),
        ("course", _("Course")),
        ("course_run", _("Course run")),
        ("training", _("Training")),
        ("final_exam", _("Final exam")),
        ("attempt", _("Attempt no.")),
        ("started", _("Started")),
        ("result", _("Result")),
        ("score", _("Score (%)")),
        ("best_score", _("Best score (%)")),
        ("correct", _("Correct answers")),
        ("incorrect", _("Incorrect answers")),
        ("time_spent", _("Time spent (min)")),
    ]
    rows = (
        {
            "username": a.trainee.user.username,
            "full_name": a.trainee.user.get_full_name(),
            "course": a.course.name_course,
            "course_run": a.trainee_course.run_number,
            "training": a.training.name_training,
            "final_exam": a.is_final_exam_attempt,
            "attempt": a.attempt_number,
            "started": a.pub_date,
            "result": a.get_state_display(),
            "score": a.score_percentage,
            "best_score": a.best_score,
            "correct": a.correct_answers,
            "incorrect": a.incorrect_answers,
            "time_spent": a.time_spent,
        }
        for a in attempts
    )
    return progress_report.build_dataset(_("Training attempts"), columns, rows)


def answers_dataset(filters):
    """Una fila por respuesta, lista para análisis estadístico."""
    answers = (
        answers_queryset(filters)
        .select_related(
            "block_answer__trainee_Training__trainee__user",
            "block_answer__trainee_Training__course",
            "block_answer__trainee_Training__training",
            "block_answer__trainee_Training__trainee_course",
            "block_answer__block",
            "deploy",
            "selectedChoice",
        )
        .order_by("block_answer__trainee_Training__trainee__user__username", "id")
    )
    attempt_numbers = dict(
        TraineeTraining.objects.filter(
            pk__in=answers.values("block_answer__trainee_Training")
        )
        .annotate(number=progress_report.attempt_number_subquery())
        .values_list("pk", "number")
    )
    columns = [
        ("username", _("Username")),
        ("course", _("Course")),
        ("course_run", _("Course run")),
        ("training", _("Training")),
        ("attempt", _("Attempt no.")),
        ("started", _("Attempt started")),
        ("block", _("Block")),
        ("question_id", _("Question ID")),
        ("question", _("Question")),
        ("selected", _("Selected option")),
        ("correct", _("Correct")),
    ]
    rows = []
    for answer in answers:
        attempt = answer.block_answer.trainee_Training
        rows.append(
            {
                "username": attempt.trainee.user.username,
                "course": attempt.course.name_course,
                "course_run": attempt.trainee_course.run_number,
                "training": attempt.training.name_training,
                "attempt": attempt_numbers.get(attempt.pk),
                "started": attempt.pub_date,
                "block": answer.block_answer.block.name_block,
                "question_id": answer.deploy_id,
                "question": answer.deploy.question,
                "selected": answer.selectedChoice.choice,
                "correct": answer.is_correct,
            }
        )
    return progress_report.build_dataset(_("Answers"), columns, rows)


def surveys_dataset(filters):
    surveys = (
        surveys_queryset(filters)
        .select_related("trainee__user", "training")
        .order_by("pub_date", "id")
    )
    columns = [
        ("username", _("Username")),
        ("training", _("Training")),
        ("date", _("Date")),
        ("stars", _("Stars")),
        ("course_rating", _("Course rating")),
        ("training_method", _("Training method")),
        ("explanations", _("Explanations")),
    ]
    rows = (
        {
            "username": s.trainee.user.username,
            "training": s.training.name_training,
            "date": s.pub_date,
            "stars": s.stars,
            "course_rating": s.get_course_rating_display(),
            "training_method": s.get_training_method_display(),
            "explanations": s.get_explanations_display(),
        }
        for s in surveys
    )
    return progress_report.build_dataset(_("Feedback surveys"), columns, rows)


# --- Registro de exportaciones ---


@dataclass
class Export:
    key: str
    title: str
    description: str
    row_label: str  # qué cuenta la cantidad que se muestra en la tarjeta
    permissions: tuple
    filters: tuple
    count: Callable
    dataset: Callable

    def allowed(self, user):
        return user.has_perms(self.permissions)


VIEW_PROGRESS = ("userApp.view_trainee", "trainingApp.view_traineetraining")

EXPORTS = (
    Export(
        key="course-progress",
        title=gettext_lazy("Progress by course"),
        description=gettext_lazy(
            "One row per trainee and course: progress, trainings passed and failed, average, "
            "next step, final exam and last activity. For follow-up."
        ),
        row_label=gettext_lazy("trainees"),
        permissions=VIEW_PROGRESS,
        filters=(GROUP, COURSE),
        count=lambda f: trainees_queryset(f).count(),
        dataset=lambda f: progress_report.course_progress_dataset(
            trainees_queryset(f), f.course
        ),
    ),
    Export(
        key="training-progress",
        title=gettext_lazy("Progress by training"),
        description=gettext_lazy(
            "One row per trainee, course and training (including the final exam): result, "
            "attempts used, best and last score. Shows where each trainee gets stuck."
        ),
        row_label=gettext_lazy("trainees"),
        permissions=VIEW_PROGRESS,
        filters=(GROUP, COURSE),
        count=lambda f: trainees_queryset(f).count(),
        dataset=lambda f: progress_report.training_progress_dataset(
            trainees_queryset(f), f.course
        ),
    ),
    Export(
        key="attempts",
        title=gettext_lazy("Training attempts"),
        description=gettext_lazy(
            "One row per attempt: attempt number, start date, result, score, correct and "
            "incorrect answers and time spent."
        ),
        row_label=gettext_lazy("attempts"),
        permissions=("trainingApp.view_traineetraining",),
        filters=(GROUP, COURSE, DATES),
        count=lambda f: attempts_queryset(f).count(),
        dataset=attempts_dataset,
    ),
    Export(
        key="answers",
        title=gettext_lazy("Answers"),
        description=gettext_lazy(
            "One row per answered question: trainee, course, training, attempt, block, question, "
            "selected option and whether it was correct. For statistical analysis."
        ),
        row_label=gettext_lazy("answers"),
        permissions=("trainingApp.view_trainingquestionanswer",),
        filters=(GROUP, COURSE, DATES),
        count=lambda f: answers_queryset(f).count(),
        dataset=answers_dataset,
    ),
    Export(
        key="surveys",
        title=gettext_lazy("Feedback surveys"),
        description=gettext_lazy(
            "One row per survey answered at the end of a training: stars and opinions."
        ),
        row_label=gettext_lazy("surveys"),
        permissions=("trainingApp.view_comment",),
        filters=(GROUP, COURSE, DATES),
        count=lambda f: surveys_queryset(f).count(),
        dataset=surveys_dataset,
    ),
)

FILTER_LABELS = {
    GROUP: gettext_lazy("group"),
    COURSE: gettext_lazy("course"),
    DATES: gettext_lazy("dates"),
}


def allowed_exports(user):
    return [export for export in EXPORTS if export.allowed(user)]


def can_view_exports(request):
    """Permiso del ítem del menú: al menos una exportación disponible."""
    return bool(allowed_exports(request.user))


# --- Vista ---


def exports_view(request):
    exports = allowed_exports(request.user)
    if not exports:
        raise PermissionDenied
    # GET: los filtros quedan en la URL y la descarga no modifica nada
    form = ExportFilterForm(request.GET or None)
    valid = form.is_valid() if form.is_bound else True
    if not form.is_bound:
        # Sin filtros en la URL valen los iniciales del formulario (fechas del último mes)
        data = {name: field.initial for name, field in form.fields.items()}
    else:
        data = form.cleaned_data if valid else {}
    filters = Filters(
        group=data.get("group"),
        course=data.get("course"),
        date_from=data.get("date_from"),
        date_to=data.get("date_to"),
    )

    requested = request.GET.get("export")
    export = next((e for e in exports if e.key == requested), None)
    if export is not None and valid:
        extension = data.get("file_format") or form.fields["file_format"].initial
        content, content_type = progress_report.export_response_content(
            export.dataset(filters), extension
        )
        response = HttpResponse(content, content_type=content_type)
        filename = f"{export.key}-{timezone.localdate():%Y-%m-%d}.{extension}"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    cards = [
        {
            "export": export,
            "count": export.count(filters) if valid else None,
            "filters": ", ".join(str(FILTER_LABELS[f]) for f in export.filters),
        }
        for export in exports
    ]
    context = {
        **admin.site.each_context(request),
        "title": _("Data exports"),
        "form": form,
        "cards": cards,
    }
    return TemplateResponse(request, "admin/trainingApp/exports.html", context)
