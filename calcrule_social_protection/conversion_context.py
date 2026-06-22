"""Contexte partagé pour une passe de calcul payroll (évite requêtes répétées)."""


class ConversionContext:
    entity_content_type_id = None
    payment_plan_content_type_id = None
    line_content_type_id = None
    reserved_codes = None
    group_individual_by_group_id = None
    defer_code_generation = False

    @classmethod
    def begin(cls, entity_model, payment_plan, line_model=None, defer_code_generation=False):
        from django.contrib.contenttypes.models import ContentType

        cls.entity_content_type_id = ContentType.objects.get_for_model(entity_model).id
        cls.payment_plan_content_type_id = ContentType.objects.get_for_model(payment_plan).id
        line_model = line_model or entity_model
        cls.line_content_type_id = ContentType.objects.get_for_model(line_model).id
        cls.reserved_codes = set()
        cls.group_individual_by_group_id = {}
        cls.defer_code_generation = defer_code_generation

    @classmethod
    def end(cls):
        cls.entity_content_type_id = None
        cls.payment_plan_content_type_id = None
        cls.line_content_type_id = None
        cls.reserved_codes = None
        cls.group_individual_by_group_id = None
        cls.defer_code_generation = False

    @classmethod
    def reserve_code(cls, code):
        if cls.reserved_codes is not None:
            cls.reserved_codes.add(code)

    @classmethod
    def is_code_reserved(cls, code):
        return cls.reserved_codes is not None and code in cls.reserved_codes
