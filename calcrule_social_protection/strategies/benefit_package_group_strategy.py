from social_protection.models import GroupBeneficiary

from calcrule_social_protection.converters import (
    GroupToBillConverter,
    GroupToBillItemConverter,
    GroupToBenefitConverter
)
from calcrule_social_protection.strategies.benefit_package_base_strategy import BaseBenefitPackageStrategy


class GroupBenefitPackageStrategy(BaseBenefitPackageStrategy):
    TYPE = "GROUP"
    BENEFICIARY_OBJECT = GroupBeneficiary
    BENEFICIARY_TYPE = "group"

    @classmethod
    def _enrich_conversion_kwargs(cls, payment_plan, **kwargs):
        group = kwargs.get("group")
        return {
            "entity": group,
            "converter": GroupToBillConverter,
            "converter_item": GroupToBillItemConverter,
            "converter_benefit": GroupToBenefitConverter,
            **kwargs,
        }

    @classmethod
    def convert(cls, payment_plan, **kwargs):
        group = kwargs.get('group', None)
        additional_parameters = {
            "entity": group,
            "converter": GroupToBillConverter,
            "converter_item": GroupToBillItemConverter,
            "converter_benefit": GroupToBenefitConverter,
            **kwargs
        }
        return super().convert(payment_plan, **additional_parameters)
