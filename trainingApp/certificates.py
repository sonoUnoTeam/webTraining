"""
Certificados de aprobación de un curso.

- `certificate_trainee_course(trainee, course)`: vuelta del curso que da derecho al certificado
  (la activa, aprobada con el examen final); si no, None.
- `issue_certificate(trainee_course)`: registra el certificado la primera vez (código único y
  copia de los datos) y después devuelve siempre el mismo.
- `build_pdf(...)`: dibuja el PDF (A4 apaisado) con reportlab a partir de una plantilla.

La plantilla (`CertificateTemplate.for_course`) es la propia del curso, la general o la
incorporada: fondo, título, texto con variables ({name}, {course}, {date}) y hasta dos firmas.
Los textos salen en el idioma activo (el de la URL de descarga). El puntaje no figura.
"""

from io import BytesIO
from xml.sax.saxutils import escape

from django.db import IntegrityError, transaction
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from modeltranslation.settings import AVAILABLE_LANGUAGES
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

from . import rules
from .models import (
    CERTIFICATE_PLACEHOLDERS,
    PLACEHOLDER_PATTERN,
    Certificate,
    CertificateTemplate,
    TraineeCourse,
)

PAGE_WIDTH, PAGE_HEIGHT = landscape(A4)


# --- Emisión ---


def certificate_trainee_course(trainee, course):
    """Vuelta activa aprobada (examen final aprobado) del curso, o None."""
    trainee_course = rules.current_trainee_course(trainee, course)
    if (
        trainee_course.state != TraineeCourse.StateTraineeCourse.Completed
        or not trainee_course.exam_passed
    ):
        return None
    return trainee_course


def issue_certificate(trainee_course):
    """
    Certificado de la vuelta: lo crea la primera vez con la plantilla que corresponde al curso y una
    copia del nombre, el curso (en cada idioma) y la fecha de aprobación; después devuelve siempre
    el mismo.
    """
    existing = Certificate.objects.filter(trainee_course=trainee_course).first()
    if existing is not None:
        return existing
    user = trainee_course.trainee.user
    course = trainee_course.course
    template = CertificateTemplate.for_course(course)
    # Nombre del curso en cada idioma; si falta una traducción, el del idioma por defecto
    course_names = {
        f"course_name_{lang}": getattr(course, f"name_course_{lang}")
        or course.name_course_en
        or course.name_course
        for lang in AVAILABLE_LANGUAGES
    }
    for _attempt in range(3):
        try:
            with transaction.atomic():
                return Certificate.objects.create(
                    trainee_course=trainee_course,
                    # La incorporada no está guardada: queda sin plantilla y se resuelve al descargar
                    template=template if template.pk else None,
                    trainee_name=user.get_full_name() or user.username,
                    issued_date=trainee_course.completion_date or timezone.now(),
                    **course_names,
                )
        except IntegrityError:
            # Dos pedidos a la vez (el otro ya lo creó) o, muy raro, un código repetido: otro intento
            existing = Certificate.objects.filter(trainee_course=trainee_course).first()
            if existing is not None:
                return existing
    raise RuntimeError("Could not generate a unique certificate code")


def certificate_values(certificate):
    """Valores de las variables de la plantilla para un certificado emitido."""
    return {
        "name": certificate.trainee_name,
        "course": certificate.course_name,
        "date": formats.date_format(
            timezone.localtime(certificate.issued_date), "DATE_FORMAT"
        ),
    }


def sample_values():
    """Valores de ejemplo para la vista previa de una plantilla en el admin."""
    return {
        "name": "Ada Lovelace",
        "course": _("Sample course"),
        "date": formats.date_format(timezone.localdate(), "DATE_FORMAT"),
    }


# --- PDF ---


def fill(text, values, bold=False):
    """
    Reemplaza las variables en `text` con texto escapado para los Paragraph de reportlab
    (que interpretan un subconjunto de XML). Variables desconocidas quedan tal cual.
    """
    known = set(CERTIFICATE_PLACEHOLDERS)

    def replace(match):
        name = match.group(1)
        if name not in known:
            return match.group(0)
        value = escape(str(values.get(name, "")))
        return f"<b>{value}</b>" if bold else value

    # Primero se escapa el texto de la plantilla y después se insertan los valores (ya escapados)
    escaped = escape(text or "")
    return PLACEHOLDER_PATTERN.sub(replace, escaped).replace("\n", "<br/>")


def image_reader(field_file):
    """ImageReader de un ImageField, o None si no hay archivo o no se puede leer."""
    if not field_file:
        return None
    try:
        with field_file.open("rb") as handle:
            return ImageReader(BytesIO(handle.read()))
    except (OSError, ValueError):
        return None


def draw_border(pdf, color):
    pdf.setStrokeColor(color)
    pdf.setLineWidth(3)
    pdf.rect(1.2 * cm, 1.2 * cm, PAGE_WIDTH - 2.4 * cm, PAGE_HEIGHT - 2.4 * cm)
    pdf.setLineWidth(0.8)
    pdf.rect(1.6 * cm, 1.6 * cm, PAGE_WIDTH - 3.2 * cm, PAGE_HEIGHT - 3.2 * cm)


def draw_signers(pdf, signers, color):
    if not signers:
        return
    slot = PAGE_WIDTH / len(signers)
    line_y = 4.4 * cm
    for index, signer in enumerate(signers):
        center = slot * index + slot / 2
        image = image_reader(signer["image"])
        if image is not None:
            pdf.drawImage(
                image,
                center - 3 * cm,
                line_y + 0.15 * cm,
                width=6 * cm,
                height=1.8 * cm,
                preserveAspectRatio=True,
                anchor="s",
                mask="auto",
            )
        pdf.setStrokeColor(color)
        pdf.setLineWidth(0.8)
        pdf.line(center - 3.2 * cm, line_y, center + 3.2 * cm, line_y)
        pdf.setFillColor(color)
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawCentredString(center, line_y - 0.55 * cm, signer["name"])
        pdf.setFont("Helvetica", 9)
        pdf.drawCentredString(center, line_y - 1.0 * cm, signer["role"])


def build_pdf(template, values, code=""):
    """PDF del certificado con la plantilla y los valores de las variables; `code` va al pie."""
    color = HexColor(template.text_color or "#1f2937")
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(PAGE_WIDTH, PAGE_HEIGHT))
    title_text = PLACEHOLDER_PATTERN.sub(
        lambda match: str(values.get(match.group(1), match.group(0))),
        template.title or "",
    )
    pdf.setTitle(f"{title_text} – {values.get('name', '')}")
    pdf.setAuthor("SonoUno")

    background = image_reader(template.background)
    if background is not None:
        pdf.drawImage(background, 0, 0, width=PAGE_WIDTH, height=PAGE_HEIGHT)
    else:
        draw_border(pdf, color)

    title_style = ParagraphStyle(
        "title",
        fontName="Helvetica-Bold",
        fontSize=34,
        leading=40,
        alignment=TA_CENTER,
        textColor=color,
    )
    body_style = ParagraphStyle(
        "body",
        fontName="Helvetica",
        fontSize=16,
        leading=24,
        alignment=TA_CENTER,
        textColor=color,
    )
    # Título y texto centrados (horizontal y verticalmente) en la zona libre entre el margen
    # superior y las firmas; si no entran, se achica la letra
    zone_bottom, zone_top = 6.6 * cm, PAGE_HEIGHT - 3.2 * cm
    width = PAGE_WIDTH - 6 * cm
    gap = 0.9 * cm
    for scale in (1, 0.85, 0.7, 0.55):
        title_style.fontSize, title_style.leading = 34 * scale, 40 * scale
        body_style.fontSize, body_style.leading = 16 * scale, 24 * scale
        title = Paragraph(fill(template.title, values), title_style)
        body = Paragraph(fill(template.body, values, bold=True), body_style)
        _w, title_height = title.wrap(width, zone_top - zone_bottom)
        _w, body_height = body.wrap(width, zone_top - zone_bottom)
        total = title_height + gap + body_height
        if total <= zone_top - zone_bottom:
            break
    top = (zone_top + zone_bottom) / 2 + total / 2
    title.drawOn(pdf, 3 * cm, top - title_height)
    body.drawOn(pdf, 3 * cm, top - title_height - gap - body_height)

    draw_signers(pdf, template.signers(), color)

    if code:
        pdf.setFillColor(color)
        pdf.setFont("Helvetica", 8)
        pdf.drawCentredString(
            PAGE_WIDTH / 2,
            2.1 * cm,
            _("Certificate code: %(code)s") % {"code": code},
        )

    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def certificate_pdf(certificate, template):
    return build_pdf(
        template, certificate_values(certificate), code=certificate.formatted_code
    )
