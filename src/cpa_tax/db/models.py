"""Database schema.

Tenancy: Firm (CPA practice) -> Client (business) -> Employee. Every
tenant-scoped row carries firm_id, and every query in the service layer
filters on it (see services.scoped).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

Money = Numeric(14, 2)
Rate = Numeric(9, 6)


class Base(DeclarativeBase):
    pass


class Firm(Base):
    """A tenant: a CPA practice with many clients, or a business that signed
    up on its own (kind="business", exactly one Client)."""

    __tablename__ = "firm"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16), default="cpa_firm")   # cpa_firm | business
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class User(Base):
    __tablename__ = "app_user"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    # cpa_admin | cpa_staff | client_contact | business_owner | accountant
    role: Mapped[str] = mapped_column(String(32))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("client.id"))  # set for client-scoped roles
    password_hash: Mapped[str | None] = mapped_column(String(200))


class ApiToken(Base):
    """A bearer token: one per API key or browser login. Only the hash is stored."""

    __tablename__ = "api_token"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="api")   # api | session
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class Client(Base):
    __tablename__ = "client"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    legal_name: Mapped[str] = mapped_column(String(200))
    ein_encrypted: Mapped[str | None] = mapped_column(String(500))   # a sole proprietor without employees may have none yet
    ein_last4: Mapped[str | None] = mapped_column(String(4))
    home_state: Mapped[str] = mapped_column(String(2))
    # sole_prop | single_member_llc | partnership | s_corp | c_corp
    entity_type: Mapped[str] = mapped_column(String(24), default="single_member_llc")
    address: Mapped[dict] = mapped_column(JSON, default=dict)
    owner_tax: Mapped[dict] = mapped_column(JSON, default=dict)   # owner's filing status, prior-year tax and AGI
    deposit_schedule: Mapped[str] = mapped_column(String(16), default="monthly")  # monthly | semiweekly
    fiscal_year_end_month: Mapped[int] = mapped_column(Integer, default=12)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())

    state_accounts: Mapped[list[ClientStateAccount]] = relationship(back_populates="client")


class ClientStateAccount(Base):
    """Per-state registration: account number and the employer's assigned rates."""

    __tablename__ = "client_state_account"
    __table_args__ = (UniqueConstraint("client_id", "state"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"))
    state: Mapped[str] = mapped_column(String(2))
    sui_account_number: Mapped[str | None] = mapped_column(String(64))
    sui_rate: Mapped[Decimal | None] = mapped_column(Rate)
    employee_count: Mapped[int] = mapped_column(Integer, default=0)
    pfml_employer_opt_in: Mapped[bool] = mapped_column(Boolean, default=False)
    lni_employer_hourly: Mapped[Decimal | None] = mapped_column(Rate)
    lni_employee_hourly: Mapped[Decimal | None] = mapped_column(Rate)

    client: Mapped[Client] = relationship(back_populates="state_accounts")


class Employee(Base):
    __tablename__ = "employee"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    ssn_encrypted: Mapped[str] = mapped_column(String(500))
    ssn_last4: Mapped[str] = mapped_column(String(4))
    address: Mapped[dict] = mapped_column(JSON, default=dict)
    work_state: Mapped[str] = mapped_column(String(2))
    resident_state: Mapped[str] = mapped_column(String(2))   # kept separate for multi-state later
    employment_type: Mapped[str] = mapped_column(String(16), default="full_time")  # full_time | part_time | seasonal | temporary
    job_title: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(320))
    pay_type: Mapped[str] = mapped_column(String(16))        # salary | hourly
    pay_rate: Mapped[Decimal] = mapped_column(Money)          # per period for salary, per hour for hourly
    pay_frequency: Mapped[str] = mapped_column(String(16))
    hire_date: Mapped[dt.date] = mapped_column(Date)
    termination_date: Mapped[dt.date | None] = mapped_column(Date)
    exemptions: Mapped[list] = mapped_column(JSON, default=list)   # e.g. ["WA_CARES"]

    certificates: Mapped[list[WithholdingCertificate]] = relationship(
        back_populates="employee", order_by="WithholdingCertificate.effective_from"
    )


class WithholdingCertificate(Base):
    """Withholding certificate history, per jurisdiction.

    Federal W-4 today (jurisdiction "US"); California DE 4 in phase 2 uses
    the same table with jurisdiction "CA" and its own fields in ``data``.
    """

    __tablename__ = "withholding_certificate"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    jurisdiction: Mapped[str] = mapped_column(String(2), default="US")
    form: Mapped[str] = mapped_column(String(16), default="W-4")
    effective_from: Mapped[dt.date] = mapped_column(Date)
    data: Mapped[dict] = mapped_column(JSON)

    employee: Mapped[Employee] = relationship(back_populates="certificates")


class Contractor(Base):
    """An independent contractor paid by the business (Form 1099-NEC)."""

    __tablename__ = "contractor"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    business_name: Mapped[str | None] = mapped_column(String(200))
    # individual | sole_prop | llc | partnership | corporation
    entity_type: Mapped[str] = mapped_column(String(16), default="individual")
    is_attorney: Mapped[bool] = mapped_column(Boolean, default=False)
    tin_type: Mapped[str | None] = mapped_column(String(4))          # ssn | ein
    tin_encrypted: Mapped[str | None] = mapped_column(String(500))
    tin_last4: Mapped[str | None] = mapped_column(String(4))
    w9_received_on: Mapped[dt.date | None] = mapped_column(Date)
    address: Mapped[dict] = mapped_column(JSON, default=dict)
    email: Mapped[str | None] = mapped_column(String(320))

    payments: Mapped[list[ContractorPayment]] = relationship(back_populates="contractor", order_by="ContractorPayment.paid_on")


class ContractorPayment(Base):
    __tablename__ = "contractor_payment"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractor.id"), index=True)
    paid_on: Mapped[dt.date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(Money)               # gross amount owed for the work
    backup_withholding: Mapped[Decimal] = mapped_column(Money, default=0)
    method: Mapped[str] = mapped_column(String(24))              # check | ach | cash | zelle | card | third_party_network
    memo: Mapped[str | None] = mapped_column(String(200))
    journal_entry_id: Mapped[int | None] = mapped_column(ForeignKey("journal_entry.id"))

    contractor: Mapped[Contractor] = relationship(back_populates="payments")


class PayRun(Base):
    __tablename__ = "pay_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    period_start: Mapped[dt.date] = mapped_column(Date)
    period_end: Mapped[dt.date] = mapped_column(Date)
    pay_date: Mapped[dt.date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16), default="draft")   # draft | approved
    journal_entry_id: Mapped[int | None] = mapped_column(ForeignKey("journal_entry.id"))

    stubs: Mapped[list[PayStub]] = relationship(back_populates="pay_run")


class PayStub(Base):
    __tablename__ = "pay_stub"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    pay_run_id: Mapped[int] = mapped_column(ForeignKey("pay_run.id"), index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employee.id"), index=True)
    pay_date: Mapped[dt.date] = mapped_column(Date, index=True)
    gross: Mapped[Decimal] = mapped_column(Money)
    fit_wages: Mapped[Decimal] = mapped_column(Money)
    fica_wages: Mapped[Decimal] = mapped_column(Money)
    net_pay: Mapped[Decimal] = mapped_column(Money)
    inputs: Mapped[dict] = mapped_column(JSON)      # earnings, deductions, W-4 used: enough to recompute
    warnings: Mapped[list] = mapped_column(JSON, default=list)

    pay_run: Mapped[PayRun] = relationship(back_populates="stubs")
    lines: Mapped[list[PayStubLine]] = relationship(back_populates="stub")


class PayStubLine(Base):
    """One earning, deduction or tax on a stub, with the rule version used."""

    __tablename__ = "pay_stub_line"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    stub_id: Mapped[int] = mapped_column(ForeignKey("pay_stub.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))         # earning | deduction | tax
    code: Mapped[str] = mapped_column(String(32))
    payer: Mapped[str | None] = mapped_column(String(16))
    taxable_wages: Mapped[Decimal | None] = mapped_column(Money)
    hours: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    amount: Mapped[Decimal] = mapped_column(Money)
    rule_ref: Mapped[str | None] = mapped_column(String(64))
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    stub: Mapped[PayStub] = relationship(back_populates="lines")


class Account(Base):
    __tablename__ = "account"
    __table_args__ = (UniqueConstraint("client_id", "number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    number: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(16))   # asset | liability | equity | income | expense


class JournalEntry(Base):
    __tablename__ = "journal_entry"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    entry_date: Mapped[dt.date] = mapped_column(Date, index=True)
    memo: Mapped[str] = mapped_column(String(500))
    source_type: Mapped[str] = mapped_column(String(32))   # manual | pay_run | bank_import
    source_id: Mapped[int | None] = mapped_column(Integer)

    lines: Mapped[list[LedgerLine]] = relationship(back_populates="entry")


class LedgerLine(Base):
    __tablename__ = "ledger_line"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("journal_entry.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"), index=True)
    debit: Mapped[Decimal] = mapped_column(Money, default=0)
    credit: Mapped[Decimal] = mapped_column(Money, default=0)
    memo: Mapped[str | None] = mapped_column(String(200))

    entry: Mapped[JournalEntry] = relationship(back_populates="lines")
    account: Mapped[Account] = relationship()


class Deadline(Base):
    __tablename__ = "deadline"
    __table_args__ = (UniqueConstraint("client_id", "kind", "jurisdiction", "period_label"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))          # form or deposit type, e.g. "941", "FED_DEPOSIT"
    jurisdiction: Mapped[str] = mapped_column(String(2))
    period_label: Mapped[str] = mapped_column(String(32))  # "2026-Q1", "2026", "2026-03-06 payday"
    due_date: Mapped[dt.date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16), default="open")   # open | done
    description: Mapped[str] = mapped_column(String(300))
    reminders_sent: Mapped[list] = mapped_column(JSON, default=list)  # e.g. [7, 1]


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firm.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    action: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
