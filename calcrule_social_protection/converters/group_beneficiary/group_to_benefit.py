from calcrule_social_protection.converters.builder import BuilderToBenefitConverter
from calcrule_social_protection.conversion_context import ConversionContext
from individual.models import GroupIndividual


class GroupToBenefitConverter(BuilderToBenefitConverter):
    @classmethod
    def _resolve_group_representative(cls, group_id):
        cache = ConversionContext.group_individual_by_group_id
        if cache is not None and group_id in cache:
            return cache[group_id]

        representative = (
            GroupIndividual.objects.filter(
                group_id=group_id,
                role=GroupIndividual.Role.HEAD.value,
                is_deleted=False,
            )
            .select_related("individual")
            .first()
        )
        if not representative:
            representative = (
                GroupIndividual.objects.filter(
                    group_id=group_id,
                    role=GroupIndividual.RecipientType.PRIMARY.value,
                    is_deleted=False,
                )
                .select_related("individual")
                .first()
            )
        if not representative:
            representative = (
                GroupIndividual.objects.filter(group_id=group_id, is_deleted=False)
                .select_related("individual")
                .first()
            )

        if cache is not None:
            cache[group_id] = representative
        return representative

    @classmethod
    def to_benefit_obj(cls, entity, amount, payment_plan, payment_cycle):
        group_head = cls._resolve_group_representative(entity.group.id)
        return super().to_benefit_obj(group_head, amount, payment_plan, payment_cycle)

    @classmethod
    def _build_individual(cls, benefit, entity):
        benefit["individual_id"] = f"{entity.individual.id}"
