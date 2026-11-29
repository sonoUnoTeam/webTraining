from modeltranslation.translator import TranslationOptions, translator

from .models import (
    Certificate,
    CertificateTemplate,
    Choice,
    ChoiceSet,
    ChoiceSetOption,
    Course,
    Training,
    TrainingBlock,
    TrainingQuestion,
)


class TrainingTranslationOptions(TranslationOptions):
    fields = ("name_training",)  # campos para traducir


class TrainingBlockTranslationOptions(TranslationOptions):
    fields = (
        "name_block",
        "description",
        "default_question",
    )  # campos para traducir


class TrainingQuestionTranslationOptions(TranslationOptions):
    fields = ("question", "image_description")  # campos para traducir


class ChoiceTranslationOptions(TranslationOptions):
    fields = ("choice",)


class ChoiceSetTranslationOptions(TranslationOptions):
    fields = ("name",)


class ChoiceSetOptionTranslationOptions(TranslationOptions):
    fields = ("text",)


class CourseTranslationOptions(TranslationOptions):
    fields = (
        "name_course",
        "description",
    )


class CertificateTemplateTranslationOptions(TranslationOptions):
    # El PDF sale en el idioma de la descarga: textos y cargos de las firmas en EN/ES
    fields = ("title", "body", "signer_1_role", "signer_2_role")


class CertificateTranslationOptions(TranslationOptions):
    # Copia del nombre del curso en cada idioma al emitir el certificado
    fields = ("course_name",)


translator.register(Training, TrainingTranslationOptions)
translator.register(TrainingBlock, TrainingBlockTranslationOptions)
translator.register(TrainingQuestion, TrainingQuestionTranslationOptions)
translator.register(Choice, ChoiceTranslationOptions)
translator.register(ChoiceSet, ChoiceSetTranslationOptions)
translator.register(ChoiceSetOption, ChoiceSetOptionTranslationOptions)
translator.register(Course, CourseTranslationOptions)
translator.register(CertificateTemplate, CertificateTemplateTranslationOptions)
translator.register(Certificate, CertificateTranslationOptions)
