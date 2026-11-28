"""
Reporte de progreso de los trainees para exportar desde el admin (lista de aprendices).

Dos tablas:
- `course_progress_dataset`: una fila por trainee y curso (los cursos que ve por sus grupos y los
  que tienen intentos). Sirve para el seguimiento: avance, promedio, examen final, última actividad.
- `training_progress_dataset`: una fila por trainee, curso y training (incluido el examen final):
  intentos usados, mejor puntaje, resultado. Sirve para ver dónde se traba cada trainee.

El progreso se calcula a partir de los intentos (`TraineeTraining`) con las mismas reglas que
`rules.py`, no con los campos guardados en `TraineeCourse` (`state`, `current_training_index`),
que no reflejan el avance real (un curso sin examen final nunca pasa a "Completed").
Como las reglas, solo cuenta la vuelta activa de cada curso: si un admin reinició el curso, los
intentos de las vueltas anteriores quedan en la exportación de intentos, no en este reporte.
Todo se carga con pocas consultas y se agrupa en Python, para exportar cientos de trainees.
"""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

import tablib
from django.conf import settings
from django.db.models import Count, OuterRef, Q, Subquery
from django.utils import timezone
from django.utils.translation import gettext as _

from userApp.models import Trainee

from .models import Course, CourseTraining, TraineeCourse, TraineeTraining, Training

IN_PROGRESS = TraineeTraining.StateTraineeTraining.IN_PROGRESS
PASSED = TraineeTraining.StateTraineeTraining.PASSED

# Prefijos que una planilla interpreta como fórmula: los textos que escribe el trainee
# (usuario, nombre, ocupación) se exportan con un apóstrofo delante
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


# --- Formatos de archivo ---


def export_formats():
    """Formatos habilitados en `EXPORT_FORMATS` (django-import-export) por extensión: {'csv': CSV(), ...}."""
    formats = (file_format() for file_format in settings.EXPORT_FORMATS)
    return {file_format.get_extension(): file_format for file_format in formats}


def export_response_content(dataset, extension):
    """Contenido y content type del archivo. Los de texto van en UTF-8 con BOM para que Excel lea los acentos."""
    file_format = export_formats()[extension]
    content = file_format.export_data(dataset)
    if not file_format.is_binary():
        content = content.encode("utf-8-sig")
    return content, file_format.get_content_type()


# --- Número de intento ---


def attempt_number_subquery():
    """
    Número de intento (1, 2, ...) del trainee en ese training, por fecha de inicio, dentro de la
    misma vuelta del curso (`trainee_course`): un reinicio vuelve a numerar desde 1, como las reglas.
    """
    earlier = (
        TraineeTraining.objects.filter(
            trainee_course=OuterRef("trainee_course"),
            training=OuterRef("training"),
        )
        .filter(
            Q(pub_date__lt=OuterRef("pub_date"))
            | Q(pub_date=OuterRef("pub_date"), pk__lte=OuterRef("pk"))
        )
        .order_by()
        .values("trainee")
        .annotate(count=Count("pk"))
        .values("count")
    )
    return Subquery(earlier)


# --- Valores de celda ---


def safe_text(value):
    """Texto que una planilla no ejecuta como fórmula."""
    return "'" + value if value.startswith(FORMULA_PREFIXES) else value


def cell(value):
    """Valor apto para CSV y XLSX: fechas locales sin zona horaria, Decimal como número, textos sin fórmulas."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, timedelta):
        return round(value.total_seconds() / 60, 1)
    if isinstance(value, datetime):
        # openpyxl no acepta fechas con zona horaria
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.replace(tzinfo=None, microsecond=0)
    if isinstance(value, str):
        return safe_text(value)
    return value


def build_dataset(title, columns, rows):
    """`columns`: lista de (clave, encabezado); `rows`: dicts con esas claves."""
    dataset = tablib.Dataset(headers=[header for _key, header in columns])
    dataset.title = title[:31]  # límite de Excel para el nombre de la hoja
    for row in rows:
        dataset.append([cell(row.get(key)) for key, _header in columns])
    return dataset


# --- Carga de datos ---


class TrainingSummary:
    """Intentos de un trainee en un training dentro de un curso."""

    def __init__(self, training, attempts, passing_score):
        self.training = training
        self.attempts = attempts  # ordenados por fecha
        self.finished = [a for a in attempts if a.state != IN_PROGRESS]
        self.passing_score = passing_score
        scores = [a.score_percentage or Decimal(0) for a in self.finished]
        self.best_score = max(scores) if scores else None
        self.passed = any(a.state == PASSED for a in self.finished)
        self.in_progress = any(a.state == IN_PROGRESS for a in attempts)
        self.last_finished = self.finished[-1] if self.finished else None
        self.time_spent = sum(
            (a.time_spent for a in attempts if a.time_spent), timedelta()
        )

    @property
    def is_finished(self):
        """Tiene un intento terminado: es lo que habilita el training siguiente (`rules.check_can_attempt`)."""
        return bool(self.finished)

    @property
    def attempts_left(self):
        return max(self.training.attempts_allowed - len(self.finished), 0)

    def status(self):
        if self.passed:
            return _("Passed")
        if self.in_progress:
            return _("In progress")
        if self.finished:
            return _("Not passed")
        return _("Not started")


class ProgressData:
    """Trainees, sus cursos y sus intentos, cargados una sola vez para las dos tablas."""

    def __init__(self, trainees, course=None):
        """`course`: solo ese curso (los trainees que no lo tienen quedan sin filas)."""
        trainee_ids = trainees.values("pk")
        self.trainees = list(
            Trainee.objects.filter(pk__in=trainee_ids)
            .select_related("user")
            .prefetch_related("groups")
            .order_by("user__username")
        )

        self.attempts = defaultdict(list)  # (trainee, course, training) -> intentos
        attempted_courses = defaultdict(set)  # trainee -> cursos con intentos
        # Solo la vuelta activa de cada curso, como `rules.attempts`
        for attempt in TraineeTraining.objects.filter(
            trainee__in=trainee_ids, trainee_course__is_current=True
        ).order_by("pub_date", "id"):
            key = (attempt.trainee_id, attempt.course_id, attempt.training_id)
            self.attempts[key].append(attempt)
            attempted_courses[attempt.trainee_id].add(attempt.course_id)
        # N.º de la vuelta activa por (trainee, curso); 1 si nunca abrió el curso
        self.runs = {
            (trainee_id, course_id): run
            for trainee_id, course_id, run in TraineeCourse.objects.filter(
                trainee__in=trainee_ids, is_current=True
            ).values_list("trainee_id", "course_id", "run_number")
        }

        # Cursos que ve cada trainee: activos y asignados a alguno de sus grupos (`rules.visible_courses`)
        group_courses = defaultdict(set)
        for course_id, group_id in Course.groups.through.objects.filter(
            course__state_course=Course.StateCourse.Active
        ).values_list("course_id", "traineegroup_id"):
            group_courses[group_id].add(course_id)
        self.visible = {
            trainee.pk: {
                course_id
                for group in trainee.groups.all()
                for course_id in group_courses[group.pk]
            }
            for trainee in self.trainees
        }
        self.course_ids_by_trainee = {
            trainee.pk: self.visible[trainee.pk] | attempted_courses[trainee.pk]
            for trainee in self.trainees
        }
        if course is not None:
            self.course_ids_by_trainee = {
                pk: ids & {course.pk} for pk, ids in self.course_ids_by_trainee.items()
            }

        all_course_ids = set().union(*self.course_ids_by_trainee.values())
        self.courses = {
            course.pk: course
            for course in Course.objects.filter(pk__in=all_course_ids).select_related(
                "final_exam"
            )
        }
        # Trainings activos de cada curso en orden (`rules.course_trainings`)
        self.sequences = defaultdict(list)
        for course_training in (
            CourseTraining.objects.filter(
                course_id__in=all_course_ids,
                training__state_training=Training.StateTraining.Active,
            )
            .select_related("training")
            .order_by("order", "id")
        ):
            self.sequences[course_training.course_id].append(course_training.training)
        # Trainings con intentos que ya no están en la secuencia (quitados del curso o inactivos)
        self.trainings = {
            training.pk: training
            for training in Training.objects.filter(
                pk__in={key[2] for key in self.attempts}
            )
        }

    def courses_of(self, trainee):
        courses = [self.courses[pk] for pk in self.course_ids_by_trainee[trainee.pk]]
        return sorted(courses, key=lambda course: course.name_course.lower())

    def summary(self, trainee, course, training):
        is_final_exam = course.final_exam_id == training.pk
        passing_score = (
            course.final_exam_passing_score if is_final_exam else training.passing_score
        )
        return TrainingSummary(
            training,
            self.attempts.get((trainee.pk, course.pk, training.pk), []),
            passing_score,
        )

    def extra_trainings(self, trainee, course):
        """Trainings con intentos del trainee en el curso que no son parte de la secuencia ni el examen."""
        known = {t.pk for t in self.sequences[course.pk]} | {course.final_exam_id}
        ids = {
            training_id
            for (trainee_id, course_id, training_id) in self.attempts
            if trainee_id == trainee.pk
            and course_id == course.pk
            and training_id not in known
        }
        return sorted(
            (self.trainings[pk] for pk in ids), key=lambda t: t.name_training.lower()
        )


# --- Columnas comunes ---


def trainee_columns(full):
    columns = [
        ("username", _("Username")),
        ("full_name", _("Full name")),
        ("email", _("Email")),
    ]
    if full:
        columns += [
            ("age", _("Age")),
            ("educational_level", _("Educational level")),
            ("occupation", _("Occupation")),
        ]
    columns.append(("groups", _("Trainee groups")))
    if full:
        columns += [
            ("date_joined", _("Registered on")),
            ("last_login", _("Last login")),
        ]
    return columns


def trainee_values(trainee):
    user = trainee.user
    return {
        "username": user.username,
        "full_name": user.get_full_name(),
        "email": user.email,
        "age": trainee.age,
        "educational_level": trainee.get_educationalLevel_display(),
        "occupation": trainee.occupation,
        "groups": ", ".join(sorted(str(group) for group in trainee.groups.all())),
        "date_joined": user.date_joined,
        "last_login": user.last_login,
    }


def course_values(data, trainee, course):
    return {
        "course": course.name_course,
        "course_status": course.get_state_course_display(),
        "sees_course": course.pk in data.visible[trainee.pk],
    }


# --- Progreso por curso ---


def final_exam_status(course, trainings, exam):
    """Estado del examen final; `trainings` son los resúmenes de la secuencia del curso."""
    if exam is None:
        return _("No final exam")
    if exam.passed:
        return _("Passed")
    if exam.in_progress:
        return _("In progress")
    if exam.finished:
        if exam.attempts_left:
            return _("Not passed (can retry)")
        return _("Not passed (no attempts left)")
    # Mismo criterio que `rules.final_exam_unlocked`; una vez iniciado ya no se bloquea
    if not all(summary.is_finished for summary in trainings):
        return _("Locked: trainings pending")
    # Sin trainings con puntaje el promedio es 0, como en `rules.final_exam_unlocked`
    if (average_best_score(trainings) or 0) < course.required_average_score:
        return _("Locked: average below the required")
    return _("Available")


def average_best_score(summaries):
    scores = [s.best_score for s in summaries if s.best_score is not None]
    if not scores:
        return None
    return round(sum(scores) / len(scores), 2)


def course_progress_row(data, trainee, course):
    trainings = [data.summary(trainee, course, t) for t in data.sequences[course.pk]]
    exam = (
        data.summary(trainee, course, course.final_exam) if course.final_exam else None
    )
    extra = [
        data.summary(trainee, course, t) for t in data.extra_trainings(trainee, course)
    ]
    every_summary = trainings + extra + ([exam] if exam else [])
    attempts = [a for s in every_summary for a in s.attempts]

    finished_count = sum(1 for s in trainings if s.is_finished)
    steps = len(trainings) + (1 if exam else 0)
    steps_done = finished_count + (1 if exam and exam.passed else 0)
    exam_failed_out = bool(
        exam and exam.finished and not exam.passed and not exam.attempts_left
    )

    if not attempts:
        status = _("Not started")
    elif exam_failed_out:
        status = _("Failed")
    elif finished_count == len(trainings) and (exam is None or exam.passed):
        status = _("Completed")
    else:
        status = _("In progress")

    next_step = next(
        (s.training.name_training for s in trainings if not s.is_finished), None
    )
    if next_step is None and exam and not exam.passed and not exam_failed_out:
        next_step = _("Final exam: %(training)s") % {
            "training": exam.training.name_training
        }

    last_activity = max((a.pub_date for a in attempts), default=None)
    return {
        **trainee_values(trainee),
        **course_values(data, trainee, course),
        "status": status,
        "course_run": data.runs.get((trainee.pk, course.pk), 1),
        "trainings_total": len(trainings),
        "trainings_finished": finished_count,
        "trainings_passed": sum(1 for s in trainings if s.passed),
        # Terminados sin ningún intento aprobado (aunque les queden intentos)
        "trainings_failed": sum(1 for s in trainings if s.is_finished and not s.passed),
        "progress": round(100 * steps_done / steps, 1) if steps else None,
        "average": average_best_score(trainings),
        "required_average": course.required_average_score if exam else None,
        "next_step": next_step,
        "final_exam": exam.training.name_training if exam else None,
        "final_exam_status": final_exam_status(course, trainings, exam),
        "final_exam_best": exam.best_score if exam else None,
        "final_exam_attempts": (
            f"{len(exam.finished)}/{exam.training.attempts_allowed}" if exam else None
        ),
        "attempts": len(attempts),
        "time_spent": sum((s.time_spent for s in every_summary), timedelta()),
        "first_activity": min((a.pub_date for a in attempts), default=None),
        "last_activity": last_activity,
        "days_inactive": (
            (timezone.now() - last_activity).days if last_activity else None
        ),
    }


def course_progress_dataset(trainees, only_course=None):
    data = ProgressData(trainees, only_course)
    columns = trainee_columns(full=True) + [
        ("course", _("Course")),
        ("course_status", _("Course status")),
        ("sees_course", _("Sees the course")),
        ("status", _("Progress status")),
        ("course_run", _("Course run")),
        ("progress", _("Progress (%)")),
        ("trainings_finished", _("Trainings done")),
        ("trainings_total", _("Trainings in the course")),
        ("trainings_passed", _("Trainings passed")),
        ("trainings_failed", _("Trainings failed")),
        ("average", _("Average of best scores (%)")),
        ("required_average", _("Average required for the final exam (%)")),
        ("next_step", _("Next step")),
        ("final_exam", _("Final exam")),
        ("final_exam_status", _("Final exam status")),
        ("final_exam_best", _("Final exam best score (%)")),
        ("final_exam_attempts", _("Final exam attempts used")),
        ("attempts", _("Attempts")),
        ("time_spent", _("Time spent (min)")),
        ("first_activity", _("First activity")),
        ("last_activity", _("Last activity")),
        ("days_inactive", _("Days since last activity")),
    ]
    rows = []
    for trainee in data.trainees:
        courses = data.courses_of(trainee)
        if not courses and only_course is None:
            # Igual aparece: registrado pero sin cursos asignados ni intentos
            rows.append({**trainee_values(trainee), "status": _("No courses")})
        rows.extend(course_progress_row(data, trainee, course) for course in courses)
    return build_dataset(_("Course progress"), columns, rows)


# --- Progreso por training ---


def training_progress_row(data, trainee, course, summary, position):
    last = summary.last_finished
    attempts = summary.attempts
    return {
        **trainee_values(trainee),
        **course_values(data, trainee, course),
        "position": position,
        "training": summary.training.name_training,
        "status": summary.status(),
        "attempts_used": len(summary.finished),
        "attempts_allowed": summary.training.attempts_allowed,
        "best_score": summary.best_score,
        "passing_score": summary.passing_score,
        "last_score": last.score_percentage if last else None,
        "last_correct": last.correct_answers if last else None,
        "last_incorrect": last.incorrect_answers if last else None,
        "time_spent": summary.time_spent if attempts else None,
        "first_attempt": attempts[0].pub_date if attempts else None,
        "last_attempt": attempts[-1].pub_date if attempts else None,
    }


def training_progress_dataset(trainees, only_course=None):
    data = ProgressData(trainees, only_course)
    columns = trainee_columns(full=False) + [
        ("course", _("Course")),
        ("sees_course", _("Sees the course")),
        ("position", _("Position")),
        ("training", _("Training")),
        ("status", _("Result")),
        ("attempts_used", _("Attempts used")),
        ("attempts_allowed", _("Attempts allowed")),
        ("best_score", _("Best score (%)")),
        ("passing_score", _("Passing score (%)")),
        ("last_score", _("Last score (%)")),
        ("last_correct", _("Correct answers (last attempt)")),
        ("last_incorrect", _("Incorrect answers (last attempt)")),
        ("time_spent", _("Time spent (min)")),
        ("first_attempt", _("First attempt")),
        ("last_attempt", _("Last attempt")),
    ]
    rows = []
    for trainee in data.trainees:
        for course in data.courses_of(trainee):
            for position, training in enumerate(data.sequences[course.pk], 1):
                summary = data.summary(trainee, course, training)
                rows.append(
                    training_progress_row(data, trainee, course, summary, position)
                )
            if course.final_exam:
                summary = data.summary(trainee, course, course.final_exam)
                rows.append(
                    training_progress_row(
                        data, trainee, course, summary, _("Final exam")
                    )
                )
            for training in data.extra_trainings(trainee, course):
                summary = data.summary(trainee, course, training)
                rows.append(
                    training_progress_row(
                        data, trainee, course, summary, _("Not in the course anymore")
                    )
                )
    return build_dataset(_("Progress by training"), columns, rows)
