"""
Reglas de acceso y progreso de un trainee dentro de un curso.

Centraliza las validaciones que antes estaban repartidas entre las vistas, para que
entrar directo por URL a cualquier paso del training aplique las mismas reglas que la UI.
"""

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import (
    Course,
    CourseTraining,
    TraineeCourse,
    TraineeTraining,
    Training,
    TrainingBlock,
    TrainingBlockAnswer,
)

IN_PROGRESS = TraineeTraining.StateTraineeTraining.IN_PROGRESS


def active_blocks(training):
    """Bloques activos con al menos una pregunta: son los que hay que completar en un intento."""
    return (
        TrainingBlock.objects.filter(
            training=training,
            state_block=TrainingBlock.StateBlock.Active,
            trainingquestion__isnull=False,
        )
        .distinct()
        .order_by("order", "id")
    )


def course_trainings(course):
    """Trainings activos del curso en orden secuencial."""
    return (
        CourseTraining.objects.filter(
            course=course, training__state_training=Training.StateTraining.Active
        )
        .select_related("training")
        .order_by("order", "id")
    )


def courses_of_groups(group_ids):
    """Cursos activos asignados a alguno de los grupos, sin repetir, en el orden de la lista de cursos."""
    group_ids = list(group_ids)
    if not group_ids:
        # Sin grupos no se ve nada (filtrar por una lista vacía no alcanza para expresarlo con groups=None)
        return Course.objects.none()
    return (
        Course.objects.filter(
            state_course=Course.StateCourse.Active, groups__in=group_ids
        )
        .distinct()
        .order_by("id")
    )


def visible_courses(trainee):
    """
    Cursos que el trainee ve en la lista y puede abrir: activos y asignados a alguno de sus
    grupos (la unión de lo que ve cada grupo).
    """
    return courses_of_groups(trainee.groups.values_list("id", flat=True))


def can_view_course(trainee, course):
    """
    El curso está asignado a alguno de los grupos del trainee, esté activo o no: permite revisar
    intentos de un curso ya desactivado. Para listar o abrir un curso usar `visible_courses`.
    """
    return course.groups.filter(members=trainee).exists()


def training_in_course(course, training_id):
    return (
        course.final_exam_id == training_id
        or course.trainings.filter(id=training_id).exists()
    )


def current_trainee_course(trainee, course):
    """
    Vuelta activa del trainee en el curso (la crea si no existe). Las vueltas anteriores quedan
    archivadas al reiniciar el curso desde el admin (`restart_course`).
    """
    runs = TraineeCourse.objects.filter(trainee=trainee, course=course)
    current = runs.filter(is_current=True).first()
    if current is not None:
        return current
    next_run = (runs.aggregate(last=Max("run_number"))["last"] or 0) + 1
    # Si dos pedidos la crean a la vez, la restricción única (trainee, course, run_number) hace
    # fallar a uno y get_or_create devuelve la que creó el otro
    current, _created = TraineeCourse.objects.get_or_create(
        trainee=trainee,
        course=course,
        is_current=True,
        defaults={"run_number": next_run},
    )
    return current


def restart_course(trainee_course):
    """
    Archiva la vuelta activa del trainee en el curso y crea una nueva desde cero.
    Los intentos de la vuelta archivada se conservan (historial, exportaciones) pero ya no
    cuentan para las reglas. Devuelve la vuelta nueva, o None si la vuelta no es la activa o
    todavía no tiene intentos (no hay nada que reiniciar).
    """
    with transaction.atomic():
        current = (
            TraineeCourse.objects.select_for_update()
            .filter(pk=trainee_course.pk, is_current=True)
            .first()
        )
        if current is None or not current.trainee_trainings.exists():
            return None
        current.is_current = False
        current.archived_date = timezone.now()
        current.save(update_fields=["is_current", "archived_date"])
        last_run = TraineeCourse.objects.filter(
            trainee_id=current.trainee_id, course_id=current.course_id
        ).aggregate(last=Max("run_number"))["last"]
        return TraineeCourse.objects.create(
            trainee_id=current.trainee_id,
            course_id=current.course_id,
            run_number=last_run + 1,
        )


def attempts(trainee, course, training):
    """Intentos del trainee en el training dentro de la vuelta activa del curso."""
    return TraineeTraining.objects.filter(
        trainee=trainee,
        course=course,
        training=training,
        trainee_course__is_current=True,
    )


def finished_attempts(trainee, course, training):
    return attempts(trainee, course, training).exclude(state=IN_PROGRESS)


def final_exam_unlocked(trainee, course):
    """Todos los trainings tienen un intento terminado y el promedio de los mejores puntajes alcanza el mínimo."""
    best_scores = []
    for ct in course_trainings(course):
        best = finished_attempts(trainee, course, ct.training).aggregate(
            best=Max("score_percentage")
        )["best"]
        if best is None:
            return False
        best_scores.append(float(best))
    average = sum(best_scores) / len(best_scores) if best_scores else 0
    return average >= float(course.required_average_score)


def course_to_resume(trainee):
    """
    Vuelta activa sin terminar, de un curso que el trainee todavía ve, donde tuvo actividad más
    recientemente (la del intento iniciado por última vez). None si no tiene ninguna empezada.
    """
    return (
        TraineeCourse.objects.filter(
            trainee=trainee,
            is_current=True,
            course__in=visible_courses(trainee),
            trainee_trainings__isnull=False,
        )
        .exclude(
            state__in=[
                TraineeCourse.StateTraineeCourse.Completed,
                TraineeCourse.StateTraineeCourse.Failed,
            ]
        )
        .annotate(last_activity=Max("trainee_trainings__pub_date"))
        .select_related("course")
        .order_by("-last_activity", "-id")
        .first()
    )


def trainings_completed(trainee_course):
    """(trainings del curso con al menos un intento terminado en la vuelta, total de trainings activos)."""
    training_ids = [ct.training_id for ct in course_trainings(trainee_course.course)]
    completed = (
        trainee_course.trainee_trainings.filter(training_id__in=training_ids)
        .exclude(state=IN_PROGRESS)
        .values("training")
        .distinct()
        .count()
    )
    return completed, len(training_ids)


def check_can_attempt(trainee, course, training):
    """
    Devuelve None si el trainee puede iniciar o continuar un intento de `training` en `course`;
    si no, el mensaje de error a mostrar.
    """
    if not can_view_course(trainee, course):
        return _("You do not have access to this course.")
    if not training_in_course(course, training.id):
        return _("This training is not part of the course.")
    if (
        course.state_course != Course.StateCourse.Active
        or training.state_training != Training.StateTraining.Active
    ):
        return _("This training is not available.")

    if course.final_exam_id == training.id:
        # Una vez iniciado el examen, los requisitos ya no pueden retroceder (los trainings quedan bloqueados)
        if not attempts(trainee, course, training).exists() and not final_exam_unlocked(
            trainee, course
        ):
            return _("You have not met the requirements to take the final exam yet.")
    else:
        sequence = [ct.training for ct in course_trainings(course)]
        position = next(
            (i for i, t in enumerate(sequence) if t.id == training.id), None
        )
        if position is None:
            return _("This training is not available.")
        # El training anterior debe tener al menos un intento terminado (aprobado o no)
        if (
            position > 0
            and not finished_attempts(trainee, course, sequence[position - 1]).exists()
        ):
            return _("You must complete the previous training first.")
        # Haber empezado el siguiente training o el examen final bloquea los reintentos
        if (
            position < len(sequence) - 1
            and attempts(trainee, course, sequence[position + 1]).exists()
        ):
            return _(
                "You cannot retry this training because you have already started the next one."
            )
        if (
            course.final_exam_id
            and attempts(trainee, course, course.final_exam).exists()
        ):
            return _(
                "You cannot retry this training because you have already started the final exam."
            )

    has_in_progress = (
        attempts(trainee, course, training).filter(state=IN_PROGRESS).exists()
    )
    if (
        not has_in_progress
        and finished_attempts(trainee, course, training).count()
        >= training.attempts_allowed
    ):
        return _("You have reached the maximum number of attempts for this training.")
    return None


def attempt_session_keys(course_id, training_id):
    return (
        f"current_trainee_training_id_{course_id}_{training_id}",
        f"start_time_{course_id}_{training_id}",
    )


def start_or_resume_attempt(request, trainee, course, training):
    """
    Devuelve el intento en progreso (lo crea si no existe) y lo registra en la sesión.
    Ignora IDs de sesión que apunten a intentos ajenos o ya terminados.
    """
    session_key, start_time_key = attempt_session_keys(course.id, training.id)
    in_progress = attempts(trainee, course, training).filter(state=IN_PROGRESS)

    session_attempt_id = request.session.get(session_key)
    trainee_training = (
        in_progress.filter(pk=session_attempt_id).first()
        if session_attempt_id
        else None
    )
    if trainee_training is None:
        trainee_training = in_progress.order_by("-pub_date").first()

    if trainee_training is None:
        trainee_course = current_trainee_course(trainee, course)
        trainee_training = TraineeTraining.objects.create(
            trainee_course=trainee_course,
            trainee=trainee,
            training=training,
            course=course,
            pub_date=timezone.now(),
            state=IN_PROGRESS,
            is_final_exam_attempt=(course.final_exam_id == training.id),
        )
        if trainee_course.state == TraineeCourse.StateTraineeCourse.Not_Started:
            trainee_course.state = TraineeCourse.StateTraineeCourse.In_Progress
            trainee_course.save()

    if (
        trainee_training.id != session_attempt_id
        or start_time_key not in request.session
    ):
        request.session[start_time_key] = trainee_training.pub_date.isoformat()
    request.session[session_key] = trainee_training.id
    return trainee_training


def block_completed(trainee_training, block):
    return TrainingBlockAnswer.objects.filter(
        trainee_Training=trainee_training,
        block=block,
        state_block=TrainingBlockAnswer.StateBlockAnswer.Completed,
    ).exists()


def all_blocks_completed(trainee_training):
    required = set(
        active_blocks(trainee_training.training).values_list("id", flat=True)
    )
    completed = set(
        TrainingBlockAnswer.objects.filter(
            trainee_Training=trainee_training,
            state_block=TrainingBlockAnswer.StateBlockAnswer.Completed,
        ).values_list("block_id", flat=True)
    )
    return required <= completed
