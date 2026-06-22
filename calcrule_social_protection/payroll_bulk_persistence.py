"""
Persistance bulk sécurisée pour la création de paie (factures + benefits).

Reproduit le résultat de BillService.bill_create + BenefitConsumptionService.create
+ lien facture/benefit + liaison paie, avec bulk_create et champs d'audit HistoryModel.
"""

import logging
from datetime import datetime as py_datetime
from decimal import Decimal

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction

from calcrule_social_protection.apps import CalcruleSocialProtectionConfig
from calcrule_social_protection.conversion_context import ConversionContext
from calcrule_social_protection.utils import CodeGenerator
from invoice.models import Bill, BillItem
from invoice.validation.bill import BillModelValidation
from payroll.models import BenefitAttachment, BenefitConsumption, PayrollBenefitConsumption
logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 500


def _batch_size():
    return getattr(
        CalcruleSocialProtectionConfig,
        "payroll_bulk_persist_batch_size",
        None,
    ) or DEFAULT_BATCH_SIZE


def is_bulk_persist_enabled_for_payroll(payroll):
    if payroll is None:
        return False
    return getattr(CalcruleSocialProtectionConfig, "payroll_bulk_persist_enabled", True)


def _stamp_history_instance(instance, user):
    now = py_datetime.now()
    instance.set_pk()
    instance.user_created = user
    instance.user_updated = user
    instance.date_created = now
    instance.date_updated = now
    instance.version = 1
    instance.is_deleted = False


def _parse_decimal(value):
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _parse_content_type_id(value):
    if value is None:
        return None
    return int(value)


def _parse_uuid_fk(value):
    if value is None:
        return None
    return value


def _validate_unique_codes(model, codes, label):
    if not codes:
        return
    if len(set(codes)) != len(codes):
        raise ValidationError(f"Duplicate {label} code in batch")
    existing = set(
        model.objects.filter(code__in=codes).values_list("code", flat=True)
    )
    if existing:
        raise ValidationError(f"{label} code already exists: {next(iter(existing))}")


def _assign_batch_codes(batch):
    size = len(batch)
    code_length = CalcruleSocialProtectionConfig.code_length
    bill_codes = CodeGenerator.generate_unique_codes(
        size, "invoice", "Bill", "code", code_length
    )
    benefit_codes = CodeGenerator.generate_unique_codes(
        size, "payroll", "BenefitConsumption", "code", code_length
    )
    for index, item in enumerate(batch):
        item["convert_results"]["bill_data"]["code"] = bill_codes[index]
        item["convert_results_benefit"]["benefit_data"]["code"] = benefit_codes[index]


def _build_bill(bill_data, user):
    amount = _parse_decimal(bill_data.get("amount_net"))
    bill = Bill(
        subject_id=bill_data.get("subject_id"),
        subject_type_id=_parse_content_type_id(bill_data.get("subject_type_id")),
        thirdparty_id=bill_data.get("thirdparty_id"),
        thirdparty_type_id=_parse_content_type_id(bill_data.get("thirdparty_type_id")),
        code=bill_data["code"],
        code_tp=bill_data.get("code_tp"),
        code_ext=bill_data.get("code_ext"),
        date_due=bill_data.get("date_due"),
        date_bill=bill_data.get("date_bill"),
        date_valid_from=bill_data.get("date_valid_from"),
        date_valid_to=bill_data.get("date_valid_to"),
        amount_net=amount,
        amount_total=amount,
        amount_discount=_parse_decimal(bill_data.get("amount_discount") or 0),
        status=bill_data.get("status", Bill.Status.VALIDATED.value),
        currency_tp_code=bill_data.get("currency_tp_code"),
        currency_code=bill_data.get("currency_code"),
        terms=bill_data.get("terms"),
        note=bill_data.get("note"),
        tax_analysis=bill_data.get("tax_analysis"),
    )
    _stamp_history_instance(bill, user)
    BillModelValidation.validate_unique_code_name(bill.code)
    BillModelValidation.validate_tax_analysis_format(bill.tax_analysis)
    return bill


def _build_bill_item(line_data, bill, user):
    quantity = int(line_data.get("quantity") or 1)
    unit_price = _parse_decimal(line_data.get("unit_price"))
    amount_total = _parse_decimal(line_data.get("amount_total") or unit_price)
    amount_net = (unit_price * quantity) - _parse_decimal(line_data.get("discount") or 0)
    item = BillItem(
        bill=bill,
        line_id=line_data.get("line_id"),
        line_type_id=_parse_content_type_id(line_data.get("line_type_id")),
        code=line_data.get("code") or bill.code,
        quantity=quantity,
        unit_price=unit_price,
        amount_total=amount_total,
        amount_net=amount_net,
        discount=_parse_decimal(line_data.get("discount") or 0),
        date_valid_from=line_data.get("date_valid_from"),
        date_valid_to=line_data.get("date_valid_to"),
        description=line_data.get("description"),
        details=line_data.get("details"),
    )
    _stamp_history_instance(item, user)
    return item


def _build_benefit(benefit_data, user):
    benefit = BenefitConsumption(
        individual_id=_parse_uuid_fk(benefit_data.get("individual_id")),
        code=benefit_data["code"],
        amount=_parse_decimal(benefit_data.get("amount")),
        date_due=benefit_data.get("date_due"),
        date_valid_from=benefit_data.get("date_valid_from"),
        date_valid_to=benefit_data.get("date_valid_to"),
        type=benefit_data.get("type"),
        status=benefit_data.get("status"),
        photo=benefit_data.get("photo"),
        receipt=benefit_data.get("receipt"),
    )
    _stamp_history_instance(benefit, user)
    return benefit


@transaction.atomic
def persist_payroll_beneficiary_batch(batch, user, payroll_id, payroll_service=None):
    """
    Persiste un lot convert_results + benefit_data.
    Lève ValidationError en cas de conflit ; la transaction parente annule tout.
    """
    if not batch:
        return {"success": True, "count": 0}

    _assign_batch_codes(batch)

    bill_codes = [item["convert_results"]["bill_data"]["code"] for item in batch]
    benefit_codes = [item["convert_results_benefit"]["benefit_data"]["code"] for item in batch]
    _validate_unique_codes(Bill, bill_codes, "Bill")
    _validate_unique_codes(BenefitConsumption, benefit_codes, "Benefit")

    bills = []
    bill_items = []
    benefits = []
    attachments = []
    payroll_links = []

    for item in batch:
        convert_results = item["convert_results"]
        convert_results_benefit = item["convert_results_benefit"]
        bill_data = convert_results["bill_data"]
        bill = _build_bill(bill_data, user)
        bills.append(bill)

        line_data = convert_results["bill_data_line"][0]
        bill_items.append((bill, line_data))

        benefit = _build_benefit(convert_results_benefit["benefit_data"], user)
        benefits.append(benefit)

    Bill.objects.bulk_create(bills, batch_size=_batch_size())

    items_to_create = []
    for bill, line_data in bill_items:
        items_to_create.append(_build_bill_item(line_data, bill, user))
    BillItem.objects.bulk_create(items_to_create, batch_size=_batch_size())

    BenefitConsumption.objects.bulk_create(benefits, batch_size=_batch_size())

    for bill, benefit in zip(bills, benefits):
        attachment = BenefitAttachment(bill_id=bill.id, benefit_id=benefit.id)
        _stamp_history_instance(attachment, user)
        attachments.append(attachment)

    BenefitAttachment.objects.bulk_create(attachments, batch_size=_batch_size())

    if payroll_id:
        now = py_datetime.now()
        for benefit in benefits:
            link = PayrollBenefitConsumption(payroll_id=payroll_id, benefit_id=benefit.id)
            link.set_pk()
            link.user_created = user
            link.user_updated = user
            link.date_created = now
            link.date_updated = now
            payroll_links.append(link)
        PayrollBenefitConsumption.objects.bulk_create(payroll_links, batch_size=_batch_size())

    logger.info(
        "[PayrollBulk] Persisted batch of %s bills/benefits for payroll_id=%s",
        len(batch),
        payroll_id,
    )
    return {"success": True, "count": len(batch)}


def persist_batch_with_fallback(batch, user, payroll_id, payroll_service, legacy_save_fn):
    """Bulk d'abord ; repli ligne à ligne sur le lot en cas d'échec."""
    try:
        return persist_payroll_beneficiary_batch(batch, user, payroll_id, payroll_service)
    except Exception as bulk_error:
        logger.warning(
            "[PayrollBulk] Batch failed (%s), falling back to per-item save for %s items",
            bulk_error,
            len(batch),
            exc_info=True,
        )
        for item in batch:
            legacy_save_fn(
                item["convert_results"],
                item["convert_results_benefit"],
                payroll_id,
                user,
            )
        return {"success": True, "count": len(batch), "fallback": True}
