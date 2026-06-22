import random
from django.apps import apps

from calcrule_social_protection.conversion_context import ConversionContext


class CodeGenerator:
    @classmethod
    def generate_unique_codes(cls, count, app_label, model_name, code_field_name, length):
        """Génère N codes uniques (réservation session + vérification DB par lot)."""
        if count <= 0:
            return []
        model = apps.get_model(app_label=app_label, model_name=model_name)
        allowed_chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789"
        candidates = set()
        attempts = 0
        max_attempts = count * 80

        while len(candidates) < count + 10 and attempts < max_attempts:
            attempts += 1
            code = "".join(random.choice(allowed_chars) for _ in range(length))
            if ConversionContext.is_code_reserved(code):
                continue
            candidates.add(code)

        existing = set(
            model.objects.filter(**{f"{code_field_name}__in": list(candidates)}).values_list(
                code_field_name, flat=True
            )
        )
        available = [code for code in candidates if code not in existing]
        if len(available) < count:
            extra = cls.generate_unique_codes(
                count - len(available),
                app_label,
                model_name,
                code_field_name,
                length,
            )
            available.extend(extra)

        result = available[:count]
        for code in result:
            ConversionContext.reserve_code(code)
        return result

    @classmethod
    def generate_unique_code(cls, app_label, model_name, code_field_name, length):
        allowed_chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ123456789'
        code = ''.join(random.choice(allowed_chars) for _ in range(length))

        while cls._code_exists(app_label, model_name, code_field_name, code) or ConversionContext.is_code_reserved(
            code
        ):
            code = ''.join(random.choice(allowed_chars) for _ in range(length))

        ConversionContext.reserve_code(code)
        return code

    @classmethod
    def _code_exists(cls, app_label, model_name, code_field_name, code):
        model = apps.get_model(app_label=app_label, model_name=model_name)
        try:
            return model.objects.filter(**{code_field_name: code}).exists()
        except model.DoesNotExist:
            return False
