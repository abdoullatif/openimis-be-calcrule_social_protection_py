from invoice.apps import InvoiceConfig
from invoice.models import Bill
from calcrule_social_protection.conversion_context import ConversionContext
from calcrule_social_protection.utils import CodeGenerator
from calcrule_social_protection.apps import CalcruleSocialProtectionConfig


class BuilderToBillConverter:
    TYPE = None

    @classmethod
    def to_bill_obj(cls, payment_plan, entity, amount, end_date, payment_cycle):
        bill = {}
        cls._build_subject(bill, entity)
        cls._build_thirdparty(bill, payment_plan)
        cls._build_code(bill)
        cls._build_price(bill, amount)
        cls._build_terms(bill, payment_plan, entity, end_date)
        cls._build_date_dates(bill, payment_plan, payment_cycle)
        cls._build_currency(bill)
        cls._build_status(bill)
        return bill

    @classmethod
    def _build_subject(cls, bill, entity):
        bill["subject_id"] = f"{entity.id}"
        bill["subject_type_id"] = f"{ConversionContext.entity_content_type_id}"

    @classmethod
    def _build_thirdparty(cls, bill, payment_plan):
        bill["thirdparty_id"] = f"{payment_plan.id}"
        bill["thirdparty_type_id"] = f"{ConversionContext.payment_plan_content_type_id}"

    @classmethod
    def _build_code(cls, bill):
        if ConversionContext.defer_code_generation:
            bill["code"] = "PENDING"
            return
        code = CodeGenerator.generate_unique_code(
            'invoice',
            'Bill',
            'code',
            CalcruleSocialProtectionConfig.code_length
        )
        bill["code"] = code

    @classmethod
    def _build_price(cls, bill, amount):
        bill["amount_net"] = amount

    @classmethod
    def _build_date_dates(cls, bill, payment_plan, payment_cycle):
        bill["date_due"] = f"{payment_cycle.end_date}"
        bill["date_bill"] = f"{payment_cycle.start_date}"
        bill["date_valid_from"] = f"{ payment_plan.benefit_plan.date_valid_from}"
        bill["date_valid_to"] = f"{payment_plan.benefit_plan.date_valid_to}"

    @classmethod
    def _build_currency(cls, bill):
        bill["currency_tp_code"] = InvoiceConfig.default_currency_code
        bill["currency_code"] = InvoiceConfig.default_currency_code

    @classmethod
    def _build_status(cls, bill):
        bill["status"] = Bill.Status.VALIDATED.value

    @classmethod
    def _build_terms(cls, bill, payment_plan, entity, end_date):
        pass
