"""Independent contractors: W-9 details, payments, backup withholding and
Form 1099-NEC."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax import services as svc
from cpa_tax.db.models import Client, Contractor, ContractorPayment, User
from cpa_tax.ledger import service as ledger
from cpa_tax.money import ZERO, D, cents
from cpa_tax.security.crypto import decrypt, encrypt, last4
from cpa_tax.tax_rules.loader import RuleBook, default_rulebook

CONTRACTOR_TYPES = ("individual", "sole_prop", "llc", "partnership", "corporation")
PAYMENT_METHODS = ("check", "ach", "cash", "zelle", "wire", "card", "third_party_network")


def create_contractor(session: Session, user: User, client_id: int, *, name: str, entity_type: str = "individual",
                      business_name: str | None = None, tin: str | None = None, tin_type: str | None = None,
                      w9_received_on: dt.date | None = None, is_attorney: bool = False,
                      address: dict | None = None, email: str | None = None) -> Contractor:
    svc.require_role(user, *svc.WRITE_ROLES)
    client = svc.get_client(session, user, client_id)
    if entity_type not in CONTRACTOR_TYPES:
        raise svc.InvalidRequest(f"entity_type must be one of {CONTRACTOR_TYPES}")
    c = Contractor(firm_id=client.firm_id, client_id=client.id, name=name, business_name=business_name,
                   entity_type=entity_type, is_attorney=is_attorney, address=address or {}, email=email)
    session.add(c)
    session.flush()
    if tin:
        record_w9(session, user, c.id, tin=tin, tin_type=tin_type, received_on=w9_received_on or dt.date.today())
    svc.audit(session, user, "create", "contractor", c.id, client_id=client.id)
    return c


def record_w9(session: Session, user: User, contractor_id: int, *, tin: str, tin_type: str | None,
              received_on: dt.date) -> Contractor:
    svc.require_role(user, *svc.WRITE_ROLES)
    c = get_contractor(session, user, contractor_id)
    digits = "".join(ch for ch in tin if ch.isdigit())
    if len(digits) != 9:
        raise svc.InvalidRequest("a taxpayer ID (SSN or EIN) has 9 digits")
    tin_type = tin_type or ("ein" if "-" in tin and tin.index("-") == 2 else "ssn")
    if tin_type not in ("ssn", "ein"):
        raise svc.InvalidRequest("tin_type must be ssn or ein")
    c.tin_type, c.tin_encrypted, c.tin_last4, c.w9_received_on = tin_type, encrypt(tin), last4(tin), received_on
    session.flush()
    svc.audit(session, user, "w9", "contractor", c.id)
    return c


def get_contractor(session: Session, user: User, contractor_id: int) -> Contractor:
    c = session.get(Contractor, contractor_id)
    if c is None or c.firm_id != user.firm_id:
        raise svc.NotFound("contractor not found")
    svc.get_client(session, user, c.client_id)
    return c


def list_contractors(session: Session, user: User, client_id: int) -> list[Contractor]:
    svc.get_client(session, user, client_id)
    return list(session.scalars(select(Contractor).where(Contractor.client_id == client_id).order_by(Contractor.name)))


def is_reportable_payee(c: Contractor) -> bool:
    """Payments to corporations are exempt from 1099-NEC, except for legal services."""
    return c.entity_type != "corporation" or c.is_attorney


def record_payment(session: Session, user: User, contractor_id: int, *, paid_on: dt.date, amount: Decimal,
                   method: str, memo: str | None = None, rulebook: RuleBook | None = None) -> ContractorPayment:
    """Record a payment and post it to the ledger. A reportable payee with no
    taxpayer ID on file gets 24% backup withholding, which the business owes
    the IRS (Form 945)."""
    svc.require_role(user, *svc.WRITE_ROLES)
    c = get_contractor(session, user, contractor_id)
    client = session.get(Client, c.client_id)
    if method not in PAYMENT_METHODS:
        raise svc.InvalidRequest(f"method must be one of {PAYMENT_METHODS}")
    amount = cents(amount)
    if amount <= ZERO:
        raise svc.InvalidRequest("amount must be more than 0")
    p = (rulebook or default_rulebook()).get("FORM_1099_NEC", paid_on).params
    backup = cents(ZERO)
    if c.tin_encrypted is None and is_reportable_payee(c) and method not in p["excluded_methods"]:
        backup = cents(amount * D(p["backup_withholding_rate"]))
    pay = ContractorPayment(firm_id=c.firm_id, client_id=c.client_id, contractor_id=c.id, paid_on=paid_on,
                            amount=amount, backup_withholding=backup, method=method, memo=memo)
    session.add(pay)
    session.flush()
    lines = [("6200", amount, ZERO, c.name), ("1000", ZERO, amount - backup, None)]
    if backup:
        lines.append(("2260", ZERO, backup, "Backup withholding"))
    entry = ledger.post_entry(session, client, paid_on, f"Contractor payment: {c.name}", lines,
                              source_type="contractor_payment", source_id=pay.id)
    pay.journal_entry_id = entry.id
    svc.audit(session, user, "create", "contractor_payment", pay.id, contractor_id=c.id, amount=amount)
    session.flush()
    return pay


def contractor_summary(session: Session, user: User, client_id: int, year: int,
                       rulebook: RuleBook | None = None) -> list[dict]:
    """Per contractor: what was paid this year, whether a 1099-NEC is needed and why."""
    p = (rulebook or default_rulebook()).get("FORM_1099_NEC", dt.date(year, 12, 31)).params
    threshold = D(p["threshold"])
    out = []
    for c in list_contractors(session, user, client_id):
        pays = [x for x in c.payments if x.paid_on.year == year]
        total = sum((D(x.amount) for x in pays), ZERO)
        reportable = sum((D(x.amount) for x in pays if x.method not in p["excluded_methods"]), ZERO)
        backup = sum((D(x.backup_withholding) for x in pays), ZERO)
        if not is_reportable_payee(c):
            needed, reason = False, "paid to a corporation: no 1099-NEC"
        elif backup > ZERO:
            needed, reason = True, "backup withholding was taken: a 1099-NEC is required at any amount"
        elif reportable >= threshold:
            needed, reason = True, f"paid {reportable} by check, cash or bank transfer, at least {threshold}"
        else:
            needed, reason = False, f"under the {threshold} threshold"
        out.append({
            "contractor_id": c.id, "name": c.name, "business_name": c.business_name, "entity_type": c.entity_type,
            "w9_on_file": c.tin_encrypted is not None, "tin_last4": c.tin_last4,
            "paid_total": cents(total), "reportable": cents(reportable), "backup_withholding": cents(backup),
            "needs_1099": needed, "reason": reason,
            "missing_w9": needed and c.tin_encrypted is None,
        })
    return out


def forms_1099_nec(session: Session, user: User, client_id: int, year: int, reveal_tin: bool = False) -> dict:
    client = svc.get_client(session, user, client_id)
    rows = [r for r in contractor_summary(session, user, client_id, year) if r["needs_1099"]]
    forms = []
    for r in rows:
        c = session.get(Contractor, r["contractor_id"])
        tin = None
        if c.tin_encrypted:
            tin = decrypt(c.tin_encrypted) if reveal_tin else f"***-**-{c.tin_last4}" if c.tin_type == "ssn" else f"**-***{c.tin_last4}"
        forms.append({
            "contractor_id": c.id,
            "recipient_name": c.business_name or c.name,
            "recipient_tin": tin,
            "recipient_address": c.address,
            "box1_nonemployee_compensation": r["reportable"],
            "box4_federal_withheld": r["backup_withholding"],
            "missing_tin": tin is None,
        })
    return {
        "year": year, "payer": client.legal_name,
        "payer_tin": f"**-***{client.ein_last4}" if client.ein_last4 else None,
        "forms": forms,
        "form_945_backup_withholding": cents(sum((f["box4_federal_withheld"] for f in forms), ZERO)),
    }


def payments_by_contractor(session: Session, user: User, client_id: int, year: int) -> dict[int, list[ContractorPayment]]:
    out: dict[int, list[ContractorPayment]] = defaultdict(list)
    for c in list_contractors(session, user, client_id):
        out[c.id] = [p for p in c.payments if p.paid_on.year == year]
    return out
