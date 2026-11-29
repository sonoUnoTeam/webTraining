"""
Páginas propias dentro del admin para armar cursos: estructura del curso, carga masiva de
preguntas en un bloque y vista previa de un training como lo ve el trainee.

Se registran desde `get_urls()` de los ModelAdmin (admin.py), así que usan el login, los
permisos y el layout del admin. Cada vista recibe el ModelAdmin que la registra.
"""

import os
import posixpath
import re
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import UploadedFile
from django.core.paginator import Paginator
from django.core.validators import FileExtensionValidator, validate_image_file_extension
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import translation
from django.utils.html import format_html
from django.utils.translation import gettext as _, gettext_lazy
from modeltranslation.settings import AVAILABLE_LANGUAGES
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminTextInputWidget

from . import certificates, content_checks, rules
from .media_audit import question_references
from .media_storage import (
    MEDIA_KINDS,
    has_valid_name,
    is_library_file,
    library_files,
    question_media_storage,
    readable_name,
)
from .models import (
    CertificateTemplate,
    ChoiceSet,
    Course,
    CourseTraining,
    Training,
    TrainingBlock,
    TrainingQuestion,
)


def admin_context(model_admin, request, title, **extra):
    return {
        **model_admin.admin_site.each_context(request),
        "opts": model_admin.model._meta,
        "title": title,
        **extra,
    }


# --- Estructura del curso ---


def question_tree(question):
    return {
        "question": question,
        "choices": list(question.choice_set.all()),
        "issues": content_checks.question_issues(question),
    }


def block_tree(block):
    return {
        "block": block,
        "add_question_url": reverse("admin:trainingApp_trainingquestion_add")
        + f"?block={block.pk}",
        "issues": content_checks.block_issues(block),
        "questions": [
            question_tree(question) for question in block.trainingquestion_set.all()
        ],
    }


def add_block_url(training_id):
    """Formulario de bloque nuevo con el entrenamiento ya elegido (al guardar vuelve al entrenamiento)."""
    return reverse("admin:trainingApp_trainingblock_add") + f"?training={training_id}"


def training_tree(training, is_final_exam=False):
    return {
        "training": training,
        "is_final_exam": is_final_exam,
        "add_block_url": add_block_url(training.pk),
        "issues": content_checks.training_issues(training),
        "blocks": [block_tree(block) for block in training.trainingblock_set.all()],
    }


def count_issues(trees, level):
    """Cuenta los problemas de un nivel en todo el árbol (trainings, bloques y preguntas)."""
    total = 0
    for training in trees:
        total += sum(issue.level == level for issue in training["issues"])
        for block in training["blocks"]:
            total += sum(issue.level == level for issue in block["issues"])
            for question in block["questions"]:
                total += sum(issue.level == level for issue in question["issues"])
    return total


def course_structure(request, course_id, model_admin):
    course = get_object_or_404(model_admin.get_queryset(request), pk=course_id)
    if not model_admin.has_view_permission(request, course):
        raise PermissionDenied
    course_trainings = list(
        CourseTraining.objects.filter(course=course)
        .select_related("training")
        .order_by("order", "id")
    )
    training_ids = [ct.training_id for ct in course_trainings] + (
        [course.final_exam_id] if course.final_exam_id else []
    )
    trainings = Training.objects.filter(pk__in=training_ids).prefetch_related(
        "trainingblock_set__trainingquestion_set__choice_set"
    )
    trainings_by_id = {training.pk: training for training in trainings}

    trees = [training_tree(trainings_by_id[ct.training_id]) for ct in course_trainings]
    if course.final_exam_id:
        trees.append(
            training_tree(trainings_by_id[course.final_exam_id], is_final_exam=True)
        )

    course_issues = content_checks.course_issues(course, course_trainings)
    context = admin_context(
        model_admin,
        request,
        _('Structure of "%(course)s"') % {"course": course},
        course=course,
        course_groups=course.groups.annotate(member_count=Count("members")),
        course_issues=course_issues,
        trainings=trees,
        error_count=count_issues(trees, content_checks.ERROR)
        + sum(i.level == content_checks.ERROR for i in course_issues),
        warning_count=count_issues(trees, content_checks.WARNING)
        + sum(i.level == content_checks.WARNING for i in course_issues),
    )
    return TemplateResponse(request, "admin/trainingApp/course/structure.html", context)


# --- Acceso de los grupos ---


def course_access(course):
    """Lo que ve un trainee del curso: si está activo, sus trainings activos en orden y el examen final."""
    final_exam = course.final_exam
    if final_exam and final_exam.state_training != Training.StateTraining.Active:
        final_exam = None
    return {
        "course": course,
        "active": course.state_course == Course.StateCourse.Active,
        "trainings": [ct.training for ct in rules.course_trainings(course)],
        "final_exam": final_exam,
    }


def access_html(courses, empty_message):
    """
    Resumen legible de lo que se ve: cada curso asignado con su secuencia de trainings.
    Los cursos inactivos se listan marcados porque siguen asignados aunque no se vean.
    """
    return render_to_string(
        "admin/trainingApp/traineegroup/access_summary.html",
        {
            "courses": [course_access(course) for course in courses],
            "empty_message": empty_message,
        },
    )


def group_access_html(group):
    """Qué ve un grupo: sus cursos asignados."""
    courses = (
        group.courses.select_related("final_exam").order_by("id")
        if group.pk
        else Course.objects.none()
    )
    return access_html(courses, _("This group does not see any course yet."))


def trainee_access_html(trainee):
    """Qué ve un trainee: la unión de los cursos asignados a todos sus grupos."""
    courses = (
        Course.objects.filter(groups__members=trainee)
        .select_related("final_exam")
        .distinct()
        .order_by("id")
    )
    if not trainee.groups.exists():
        return access_html(
            courses, _("Without a group the trainee does not see any course.")
        )
    return access_html(
        courses, _("The groups of this trainee do not see any course yet.")
    )


# --- Carga masiva de preguntas en un bloque ---


class MultipleFileInput(forms.ClearableFileInput):
    # Input visible (no el de Unfold, que muestra un solo nombre de archivo)
    allow_multiple_selected = True

    def __init__(self, attrs=None):
        super().__init__({"class": "bulk-upload-files", **(attrs or {})})


class MultipleFileField(forms.FileField):
    """Campo de varios archivos (patrón de la documentación de Django). Devuelve una lista."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_file_clean(item, initial) for item in data]
        cleaned = single_file_clean(data, initial)
        return [cleaned] if cleaned else []


def file_stem(uploaded_file):
    return os.path.splitext(os.path.basename(uploaded_file.name))[0].lower()


class BulkUploadForm(forms.Form):
    sounds = MultipleFileField(
        label=gettext_lazy("Sounds"),
        validators=[FileExtensionValidator(allowed_extensions=["mp3", "wav"])],
        help_text=gettext_lazy(
            "One question is created per sound (mp3 or wav), ordered by file name."
        ),
    )
    images = MultipleFileField(
        label=gettext_lazy("Images"),
        required=False,
        validators=[validate_image_file_extension],
        help_text=gettext_lazy(
            "Optional. Each image is assigned to the sound with the same file name (x.mp3 ↔ x.png)."
        ),
    )
    choice_set = forms.ModelChoiceField(
        label=gettext_lazy("Choice set"),
        queryset=ChoiceSet.objects.all(),
        required=False,
        widget=UnfoldAdminSelectWidget,
        help_text=gettext_lazy(
            "Its options are copied to every question. Afterwards, mark the correct option of each one."
        ),
    )

    def __init__(self, *args, block, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["choice_set"].initial = block.default_choice_set_id
        for lang in AVAILABLE_LANGUAGES:
            self.fields[f"question_{lang}"] = forms.CharField(
                label=gettext_lazy("Question text (%(language)s)")
                % {"language": lang.upper()},
                max_length=255,
                required=False,
                initial=getattr(block, f"default_question_{lang}"),
                widget=UnfoldAdminTextInputWidget,
            )

    def clean(self):
        cleaned_data = super().clean()
        sound_stems = {file_stem(sound) for sound in cleaned_data.get("sounds", [])}
        unmatched = [
            image.name
            for image in cleaned_data.get("images", [])
            if file_stem(image) not in sound_stems
        ]
        if unmatched:
            raise forms.ValidationError(
                _("These images do not match any sound: %(names)s.")
                % {"names": ", ".join(unmatched)}
            )
        return cleaned_data


def create_questions(block, form):
    """Crea una pregunta por sonido con su imagen, la consigna y las opciones del conjunto elegido."""
    images = {file_stem(image): image for image in form.cleaned_data["images"]}
    choice_set = form.cleaned_data["choice_set"]
    created = []
    with transaction.atomic():
        for sound in sorted(
            form.cleaned_data["sounds"], key=lambda uploaded: uploaded.name.lower()
        ):
            question = TrainingQuestion(
                block=block,
                deploy_sound=sound,
                deploy_image=images.get(file_stem(sound), ""),
            )
            for lang in AVAILABLE_LANGUAGES:
                setattr(
                    question, f"question_{lang}", form.cleaned_data[f"question_{lang}"]
                )
            question.fill_from_block_defaults()
            question.save()
            if choice_set:
                question.apply_choice_set(choice_set)
            created.append(question)
    return created


def block_bulk_upload(request, block_id, model_admin):
    block = get_object_or_404(TrainingBlock, pk=block_id)
    if not (
        model_admin.has_change_permission(request, block)
        and request.user.has_perm("trainingApp.add_trainingquestion")
    ):
        raise PermissionDenied

    if request.method == "POST":
        form = BulkUploadForm(request.POST, request.FILES, block=block)
        if form.is_valid():
            created = create_questions(block, form)
            messages.success(
                request,
                _("%(count)d questions created. Mark the correct option of each one.")
                % {"count": len(created)},
            )
            return redirect("admin:trainingApp_trainingblock_change", block.pk)
    else:
        form = BulkUploadForm(block=block)

    context = admin_context(
        model_admin,
        request,
        _('Upload questions to "%(block)s"') % {"block": block.name_block},
        training_block=block,
        form=form,
        original=block,
    )
    return TemplateResponse(
        request, "admin/trainingApp/trainingblock/bulk_upload.html", context
    )


# --- Biblioteca de medios: reutilizar imágenes y sonidos que ya están en el servidor ---

LIBRARY_PAGE_SIZE = 48
# id del campo del formulario que completa el selector (ventana abierta desde "Browse library")
PICKER_TARGET = re.compile(r"^id_[\w-]+$")


def media_library_url():
    return reverse("admin:trainingApp_trainingquestion_media_library")


class LibraryPickerWidget(UnfoldAdminTextInputWidget):
    """Ruta de un archivo de la biblioteca, con un botón que abre la biblioteca para elegirlo."""

    def __init__(self, kind, attrs=None):
        self.kind = kind
        # Lazy: el widget se crea al importar el módulo, antes de saber el idioma del request
        super().__init__(
            attrs={"placeholder": gettext_lazy("No file chosen"), **(attrs or {})}
        )

    def render(self, name, value, attrs=None, renderer=None):
        # El id se toma al hacer clic: en los inlines nuevos Django lo renombra (__prefix__ -> n)
        return format_html(
            '<span class="media-library-picker">{}<a href="{}" '
            'style="display:inline-block;margin-top:.5rem;font-weight:600;'
            'color:var(--color-primary-600)" '
            "onclick=\"window.open(this.href + '&amp;target=' + "
            "this.parentNode.querySelector('input').id, 'media_library', "
            "'width=1100,height=800'); return false;\">{}</a></span>",
            super().render(name, value, attrs, renderer),
            f"{media_library_url()}?{urlencode({'kind': self.kind})}",
            _("Browse library"),
        )


class ReuseMediaForm(forms.ModelForm):
    """
    Formulario de pregunta que, además de subir un archivo, permite elegir uno que ya está en el
    servidor (la ruta se valida contra la biblioteca y reemplaza el archivo actual de la pregunta).
    """

    reuse_sound = forms.CharField(
        label=gettext_lazy("Or reuse a sound"),
        required=False,
        max_length=255,
        widget=LibraryPickerWidget("sound"),
        help_text=gettext_lazy(
            "Pick a sound already on the server instead of uploading it again."
        ),
    )
    reuse_image = forms.CharField(
        label=gettext_lazy("Or reuse an image"),
        required=False,
        max_length=255,
        widget=LibraryPickerWidget("image"),
        help_text=gettext_lazy(
            "Pick an image already on the server instead of uploading it again."
        ),
    )
    reuse_fields = {"reuse_sound": "sound", "reuse_image": "image"}

    def clean(self):
        cleaned_data = super().clean()
        for name, kind in self.reuse_fields.items():
            path = (cleaned_data.get(name) or "").strip()
            field_name = MEDIA_KINDS[kind][1]
            if not path or field_name not in self.fields:
                continue
            if isinstance(cleaned_data.get(field_name), UploadedFile):
                self.add_error(
                    name,
                    _("Upload a file or choose one from the library, not both."),
                )
            elif not is_library_file(kind, path):
                self.add_error(name, _("This file is not in the media library."))
            else:
                cleaned_data[field_name] = path
        return cleaned_data


def library_item(path, kind, references):
    if not has_valid_name(path):
        # Sin URL, vista previa ni selección: el nombre no se puede escribir en el HTML
        return {
            "path": "",
            "name": readable_name(path),
            "invalid_name": True,
            "url": "",
            "uses": 0,
            "questions_url": "",
        }
    question_ids = references.get(path, [])
    field_name = MEDIA_KINDS[kind][1]
    return {
        "path": path,
        "name": posixpath.basename(path),
        "url": question_media_storage.url(path),
        "uses": len(question_ids),
        "questions_url": reverse("admin:trainingApp_trainingquestion_changelist")
        + "?"
        + urlencode({field_name: path}),
    }


def media_library(request, model_admin):
    if not model_admin.has_view_permission(request):
        raise PermissionDenied
    kind = request.GET.get("kind")
    kind = kind if kind in MEDIA_KINDS else "image"
    query = request.GET.get("q", "").strip()
    usage = request.GET.get("usage", "")
    target = request.GET.get("target", "")
    target = target if PICKER_TARGET.match(target) else ""

    references = question_references()
    paths = library_files(kind)
    if query:
        paths = [p for p in paths if query.lower() in posixpath.basename(p).lower()]
    if usage == "used":
        paths = [p for p in paths if p in references]
    elif usage == "unused":
        paths = [p for p in paths if p not in references]

    page = Paginator(paths, LIBRARY_PAGE_SIZE).get_page(request.GET.get("page"))
    base_query = {"kind": kind, "q": query, "usage": usage, "target": target}
    context = admin_context(
        model_admin,
        request,
        _("Media library"),
        kind=kind,
        query=query,
        usage=usage,
        target=target,
        is_popup=bool(target),
        page=page,
        items=[library_item(path, kind, references) for path in page.object_list],
        kind_tabs=[
            {
                "label": label,
                "active": key == kind,
                "url": "?" + urlencode({**base_query, "kind": key, "page": 1}),
            }
            for key, label in (("image", _("Images")), ("sound", _("Sounds")))
        ],
        page_query=urlencode({k: v for k, v in base_query.items() if v}),
    )
    return TemplateResponse(
        request, "admin/trainingApp/trainingquestion/media_library.html", context
    )


# --- Vista previa de un training ---


def training_preview(request, training_id, model_admin):
    training = get_object_or_404(model_admin.get_queryset(request), pk=training_id)
    if not model_admin.has_view_permission(request, training):
        raise PermissionDenied
    # Mismos bloques que recorre el trainee: activos y con preguntas, en orden
    blocks = rules.active_blocks(training).prefetch_related(
        "trainingquestion_set__choice_set"
    )
    context = admin_context(
        model_admin,
        request,
        _('Preview of "%(training)s"') % {"training": training},
        training=training,
        original=training,
        blocks=blocks,
        show_correct=request.GET.get("show_correct") == "1",
    )
    return TemplateResponse(request, "admin/trainingApp/training/preview.html", context)


# --- Vista previa de una plantilla de certificado ---


def certificate_template_preview(request, template_id, model_admin):
    """
    PDF de la plantilla con datos de ejemplo, para ajustar el diseño antes de usarla. `?language=`
    elige el idioma de los textos (por defecto, el del admin).
    """
    template = get_object_or_404(CertificateTemplate, pk=template_id)
    if not model_admin.has_view_permission(request, template):
        raise PermissionDenied
    language = request.GET.get("language")
    if language not in AVAILABLE_LANGUAGES:
        language = translation.get_language()
    with translation.override(language):
        pdf = certificates.build_pdf(
            template, certificates.sample_values(), code="ABCD-EFGH-JKMN"
        )
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = 'inline; filename="certificate-preview.pdf"'
    return response
