import logging

from django.db import transaction

from calcrule_social_protection.apps import CalcruleSocialProtectionConfig
from calcrule_social_protection.conversion_context import ConversionContext
from calcrule_social_protection.payroll_bulk_persistence import (
    is_bulk_persist_enabled_for_payroll,
    persist_batch_with_fallback,
)
from core.models import User
from core.utils import convert_to_python_value
from core.signals import register_service_signal
from invoice.models import Bill
from invoice.services import BillService
from social_protection.models import BeneficiaryStatus
from payroll.services import BenefitConsumptionService, PayrollService
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task
from tasks_management.services import TaskService

from calcrule_social_protection.strategies.benefit_package_strategy_interface import BenefitPackageStrategyInterface

logger = logging.getLogger(__name__)

BENEFICIARY_ITERATOR_CHUNK = 500


def _bulk_batch_size():
    return (
        getattr(CalcruleSocialProtectionConfig, "payroll_bulk_persist_batch_size", None)
        or 500
    )


class BaseBenefitPackageStrategy(BenefitPackageStrategyInterface):
    is_exceed_limit = False

    @classmethod
    def check_calculation(cls, calculation, payment_plan):
        return calculation.uuid == str(payment_plan.calculation)

    @classmethod
    def _enrich_conversion_kwargs(cls, payment_plan, **kwargs):
        """Sous-classes ajoutent entity + converters (individual / group)."""
        return kwargs

    @classmethod
    def _prepare_beneficiaries_queryset(cls, beneficiaries):
        if beneficiaries is None:
            return beneficiaries
        if cls.BENEFICIARY_TYPE == "beneficiary":
            return beneficiaries.select_related("individual")
        if cls.BENEFICIARY_TYPE == "group":
            return beneficiaries.select_related("group")
        return beneficiaries

    @classmethod
    def _prepare_conversion_payloads(cls, payment_plan, **kwargs):
        """Construit bill + benefit payloads sans persistance (même logique que convert)."""
        entity = kwargs.get("entity") or kwargs.get(cls.BENEFICIARY_TYPE)
        amount = kwargs.get("amount")
        end_date = kwargs.get("end_date")
        payment_cycle = kwargs.get("payment_cycle")
        converter = kwargs.get("converter")
        converter_item = kwargs.get("converter_item")
        converter_benefit = kwargs.get("converter_benefit")

        convert_results = cls._convert_entity_to_bill(
            converter, converter_item, payment_plan, entity, amount, end_date, payment_cycle
        )
        convert_results["user"] = kwargs.get("user")
        convert_results_benefit = cls._convert_entity_to_benefit(
            converter_benefit, payment_plan, entity, amount, payment_cycle
        )
        return convert_results, convert_results_benefit

    @classmethod
    def calculate(cls, calculation, payment_plan, **kwargs):
        payroll = kwargs.get("payroll", None)
        beneficiaries = kwargs.get("beneficiaries_queryset", None)
        if not beneficiaries:
            beneficiaries = cls.BENEFICIARY_OBJECT.objects.filter(
                benefit_plan=payment_plan.benefit_plan, status=BeneficiaryStatus.ACTIVE
            )
        beneficiaries = cls._prepare_beneficiaries_queryset(beneficiaries)

        payment_plan_parameters = payment_plan.json_ext
        user_id, start_date, end_date, payment_cycle = calculation.get_payment_cycle_parameters(**kwargs)
        user = User.objects.filter(id=user_id).first()
        payment = float(payment_plan_parameters["calculation_rule"]["fixed_batch"])
        limit = None
        if payment_plan_parameters["calculation_rule"]["limit_per_single_transaction"] != "":
            limit = float(payment_plan_parameters["calculation_rule"]["limit_per_single_transaction"])
        advanced_filters_criteria = payment_plan_parameters.get("advanced_criteria", [])
        if isinstance(advanced_filters_criteria, dict):
            advanced_filters_criteria = (
                advanced_filters_criteria.get("ACTIVE")
                or advanced_filters_criteria.get("active")
                or []
            )
        by_status = payment_plan_parameters.get("advanced_criteria_by_status")
        if not advanced_filters_criteria and isinstance(by_status, dict):
            advanced_filters_criteria = by_status.get("ACTIVE") or by_status.get("active") or []
        if not isinstance(advanced_filters_criteria, list):
            advanced_filters_criteria = []

        total_beneficiaries = beneficiaries.count()
        payroll_id = str(payroll.id) if payroll else None
        use_bulk = is_bulk_persist_enabled_for_payroll(payroll)
        bulk_batch = []
        bulk_batch_size = _bulk_batch_size()

        benefit_service = BenefitConsumptionService(user) if user else None
        payroll_service = PayrollService(user=user) if user and payroll_id else None
        processed = 0

        if payroll_id:
            from payroll.creation_progress import (
                start_payroll_creation_progress,
                update_payroll_creation_progress,
            )

            start_payroll_creation_progress(
                payroll_id,
                total_beneficiaries,
                client_mutation_id=kwargs.get("client_mutation_id"),
            )

        ConversionContext.begin(
            cls.BENEFICIARY_OBJECT,
            payment_plan,
            line_model=cls.BENEFICIARY_OBJECT,
            defer_code_generation=bool(use_bulk and payroll_id),
        )
        try:
            for beneficiary in beneficiaries.iterator(chunk_size=BENEFICIARY_ITERATOR_CHUNK):
                calculated_payment = cls._calculate_payment(
                    beneficiary, advanced_filters_criteria, payment, limit
                )

                additional_params = {
                    f"{cls.BENEFICIARY_TYPE}": beneficiary,
                    "amount": calculated_payment,
                    "user": user,
                    "end_date": end_date,
                    "payment_cycle": payment_cycle,
                    "payroll": payroll,
                    "benefit_service": benefit_service,
                    "payroll_service": payroll_service,
                }

                if cls.is_exceed_limit:
                    calculation.run_convert(payment_plan, **additional_params)
                elif use_bulk and payroll_id:
                    enriched = cls._enrich_conversion_kwargs(payment_plan, **additional_params)
                    payloads = cls._prepare_conversion_payloads(payment_plan, **enriched)
                    bulk_batch.append({
                        "convert_results": payloads[0],
                        "convert_results_benefit": payloads[1],
                    })
                    if len(bulk_batch) >= bulk_batch_size:
                        cls._flush_bulk_batch(
                            bulk_batch, user, payroll_id, payroll_service, benefit_service
                        )
                        bulk_batch.clear()
                else:
                    calculation.run_convert(payment_plan, **additional_params)

                processed += 1
                if payroll_id:
                    update_payroll_creation_progress(payroll_id, processed, total_beneficiaries)

            if use_bulk and payroll_id and bulk_batch:
                cls._flush_bulk_batch(
                    bulk_batch, user, payroll_id, payroll_service, benefit_service
                )
        finally:
            ConversionContext.end()

        return "Calculation and transformation into bills completed successfully."

    @classmethod
    def _flush_bulk_batch(cls, bulk_batch, user, payroll_id, payroll_service, benefit_service):
        def legacy_save(convert_results, convert_results_benefit, pid, usr):
            cls.create_and_save_business_entities(
                convert_results,
                convert_results_benefit,
                pid,
                usr,
                benefit_service=benefit_service,
                payroll_service=payroll_service,
                pending_payroll_benefit_ids=None,
            )

        persist_batch_with_fallback(
            bulk_batch,
            user,
            payroll_id,
            payroll_service,
            legacy_save,
        )

    @classmethod
    def _calculate_payment(cls, beneficiary, advanced_filters_criteria, payment, limit):
        for criterion in advanced_filters_criteria:
            condition = criterion["custom_filter_condition"]
            calculated_amount = float(criterion.get("amount") or 0)
            if cls._beneficiary_matches_condition(beneficiary, condition):
                payment += calculated_amount
        if limit:
            cls.is_exceed_limit = payment > limit
        else:
            cls.is_exceed_limit = False
        return payment

    @classmethod
    def _beneficiary_matches_condition(cls, beneficiary, condition):
        """Évalue le critère sur json_ext en mémoire (évite un .exists() par bénéficiaire)."""
        if "=" not in condition:
            return False
        condition_key, condition_value = condition.split("=", 1)
        parts = condition_key.split("__")
        json_key = parts[0]
        lookup = parts[1] if len(parts) > 1 else "exact"
        parsed_condition_value = convert_to_python_value(condition_value)
        json_ext = beneficiary.json_ext or {}
        individual_ext = (
            beneficiary.individual.json_ext
            if getattr(beneficiary, "individual", None)
            else {}
        ) or {}
        if json_key not in json_ext and json_key not in individual_ext:
            return False
        actual = json_ext.get(json_key)
        if actual is None:
            actual = individual_ext.get(json_key)
        if actual is None:
            return False
        actual_text = str(actual)
        expected_text = str(parsed_condition_value)
        if lookup == "icontains":
            return expected_text.lower() in actual_text.lower()
        if lookup == "contains":
            return expected_text in actual_text
        if lookup == "iexact":
            return actual_text.lower() == expected_text.lower()
        if lookup == "exact":
            return actual == parsed_condition_value or actual_text == expected_text
        if lookup == "in":
            if isinstance(parsed_condition_value, (list, tuple, set)):
                return actual in parsed_condition_value or actual_text in {str(v) for v in parsed_condition_value}
            return actual_text in expected_text
        return actual == parsed_condition_value

    @classmethod
    def _does_beneficiary_meet_condition(cls, beneficiary, condition):
        return cls._beneficiary_matches_condition(beneficiary, condition)

    @classmethod
    def convert(cls, payment_plan, **kwargs):
        entity = kwargs.get("entity", None)
        amount = kwargs.get("amount", None)
        payroll = kwargs.get("payroll", None)
        end_date = kwargs.get("end_date", None)
        converter = kwargs.get("converter")
        converter_item = kwargs.get("converter_item")
        converter_benefit = kwargs.get("converter_benefit")
        payment_cycle = kwargs.get("payment_cycle")
        benefit_service = kwargs.get("benefit_service")
        payroll_service = kwargs.get("payroll_service")
        pending_payroll_benefit_ids = kwargs.get("pending_payroll_benefit_ids")

        convert_results = cls._convert_entity_to_bill(
            converter, converter_item, payment_plan, entity, amount, end_date, payment_cycle
        )
        convert_results["user"] = kwargs.get("user", None)
        convert_results_benefit = cls._convert_entity_to_benefit(
            converter_benefit, payment_plan, entity, amount, payment_cycle
        )
        user = convert_results["user"]
        if not cls.is_exceed_limit:
            cls.create_and_save_business_entities(
                convert_results,
                convert_results_benefit,
                payroll.id if payroll else None,
                user,
                benefit_service=benefit_service,
                payroll_service=payroll_service,
                pending_payroll_benefit_ids=pending_payroll_benefit_ids,
            )
        else:
            cls.create_task_after_exceeding_limit(
                convert_results=convert_results,
                convert_results_benefit=convert_results_benefit,
                payroll=payroll,
            )

    @classmethod
    def create_and_save_business_entities(
        cls,
        convert_results,
        convert_results_benefit,
        payroll_id,
        user,
        bill_status=None,
        benefit_service=None,
        payroll_service=None,
        pending_payroll_benefit_ids=None,
    ):
        if bill_status is not None:
            convert_results["bill_data"]["status"] = bill_status
        result_bill_creation = BillService.bill_create(convert_results=convert_results)
        if not result_bill_creation or not result_bill_creation.get("success"):
            return result_bill_creation

        bill_id = result_bill_creation["data"]["id"]
        benefit_service = benefit_service or BenefitConsumptionService(user)
        benefit_result = benefit_service.create(convert_results_benefit["benefit_data"])
        if not benefit_result.get("success"):
            return result_bill_creation

        benefit_id = benefit_result["data"]["id"]
        benefit_service.create_benefit_attachment_for_bill(bill_id, benefit_id)

        if payroll_id:
            if pending_payroll_benefit_ids is not None:
                pending_payroll_benefit_ids.append(benefit_id)
            elif payroll_service:
                payroll_service.attach_benefit_to_payroll(payroll_id, benefit_id)
            else:
                PayrollService(user=user).attach_benefit_to_payroll(payroll_id, benefit_id)
        return result_bill_creation

    @classmethod
    def _convert_entity_to_bill(
        cls, converter, converter_item, payment_plan, entity, amount, end_date, payment_cycle
    ):
        bill = converter.to_bill_obj(
            payment_plan, entity, amount, end_date, payment_cycle
        )
        bill_line_items = [
            converter_item.to_bill_item_obj(payment_plan, entity, amount)
        ]
        return {
            "bill_data": bill,
            "bill_data_line": bill_line_items,
            "type_conversion": "beneficiary - bill",
        }

    @classmethod
    def _convert_entity_to_benefit(
        cls, converter_benefit, payment_plan, entity, amount, payment_cycle
    ):
        benefit = converter_benefit.to_benefit_obj(entity, amount, payment_plan, payment_cycle)
        return {
            "benefit_data": benefit,
            "type_conversion": "beneficiary - benefit",
        }

    @classmethod
    @transaction.atomic
    @register_service_signal("calcrule_social_protection.create_task")
    def create_task_after_exceeding_limit(cls, convert_results, convert_results_benefit, payroll):
        business_status = {"code": convert_results["bill_data"]["code"]}
        user = convert_results.pop("user")
        convert_results["benefit"] = convert_results_benefit
        convert_results["payroll_id"] = f"{payroll.id}"
        TaskService(user).create({
            "source": "calcrule_social_protection",
            "entity": payroll,
            "status": Task.Status.RECEIVED,
            "executor_action_event": TasksManagementConfig.default_executor_event,
            "business_event": CalcruleSocialProtectionConfig.calculate_business_event,
            "business_status": business_status,
            "data": f"{convert_results}",
        })
