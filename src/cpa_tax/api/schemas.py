from __future__ import annotations

import datetime as dt
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class FirmSignup(BaseModel):
    firm_name: str
    admin_email: str
    admin_name: str


class UserCreate(BaseModel):
    email: str
    name: str
    role: str
    client_id: int | None = None


class TokenOut(BaseModel):
    user_id: int
    firm_id: int
    api_token: str = Field(description="Shown once. Send as 'Authorization: Bearer <token>'.")


class StateAccountIn(BaseModel):
    state: str
    sui_account_number: str | None = None
    sui_rate: Decimal | None = None
    employee_count: int = 0
    pfml_employer_opt_in: bool = False
    lni_employer_hourly: Decimal | None = None
    lni_employee_hourly: Decimal | None = None


class StateAccountOut(StateAccountIn, ORM):
    id: int


class ClientCreate(BaseModel):
    legal_name: str
    ein: str | None = None
    home_state: str
    entity_type: str = "single_member_llc"
    deposit_schedule: str = "monthly"
    state_accounts: list[StateAccountIn] = []


class ClientOut(ORM):
    id: int
    legal_name: str
    ein_last4: str | None
    home_state: str
    entity_type: str
    deposit_schedule: str
    state_accounts: list[StateAccountOut] = []


class W4In(BaseModel):
    filing_status: str = "single"
    form_version: str = "2020"
    step2_checkbox: bool = False
    dependents_credit: Decimal = Decimal(0)
    other_income: Decimal = Decimal(0)
    deductions: Decimal = Decimal(0)
    extra_withholding: Decimal = Decimal(0)
    allowances: int = 0
    exempt: bool = False


class W4Version(BaseModel):
    effective_from: dt.date
    w4: W4In


class EmployeeCreate(BaseModel):
    first_name: str
    last_name: str
    ssn: str
    work_state: str
    resident_state: str | None = None
    pay_type: str
    pay_rate: Decimal
    pay_frequency: str
    hire_date: dt.date
    address: dict = {}
    exemptions: list[str] = []
    employment_type: str = "full_time"
    job_title: str | None = None
    email: str | None = None
    w4: W4In = W4In()


class EmployeeOut(ORM):
    id: int
    client_id: int
    first_name: str
    last_name: str
    ssn_last4: str
    work_state: str
    resident_state: str
    pay_type: str
    pay_rate: Decimal
    pay_frequency: str
    hire_date: dt.date
    termination_date: dt.date | None
    employment_type: str
    job_title: str | None
    exemptions: list[str]


class EmployeeUpdate(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    job_title: str | None = None
    email: str | None = None
    address: dict | None = None
    employment_type: str | None = None
    pay_type: str | None = None
    pay_rate: Decimal | None = None
    pay_frequency: str | None = None
    work_state: str | None = None
    resident_state: str | None = None
    termination_date: dt.date | None = None
    exemptions: list[str] | None = None


class BusinessSignup(BaseModel):
    business_name: str
    owner_name: str
    email: str
    password: str
    state: str
    entity_type: str = "single_member_llc"
    ein: str | None = None
    deposit_schedule: str = "monthly"


class Login(BaseModel):
    email: str
    password: str


class ContractorCreate(BaseModel):
    name: str
    entity_type: str = "individual"
    business_name: str | None = None
    tin: str | None = None
    tin_type: str | None = None
    w9_received_on: dt.date | None = None
    is_attorney: bool = False
    address: dict = {}
    email: str | None = None


class ContractorOut(ORM):
    id: int
    client_id: int
    name: str
    business_name: str | None
    entity_type: str
    is_attorney: bool
    tin_type: str | None
    tin_last4: str | None
    w9_received_on: dt.date | None


class W9In(BaseModel):
    tin: str
    tin_type: str | None = None
    received_on: dt.date


class ContractorPaymentIn(BaseModel):
    paid_on: dt.date
    amount: Decimal
    method: str
    memo: str | None = None


class ContractorPaymentOut(ORM):
    id: int
    contractor_id: int
    paid_on: dt.date
    amount: Decimal
    backup_withholding: Decimal
    method: str
    memo: str | None
    journal_entry_id: int | None


class OwnerTaxProfile(BaseModel):
    filing_status: str | None = None
    prior_year_tax: Decimal | None = None
    prior_year_agi: Decimal | None = None
    other_w2_wages: Decimal | None = None
    ownership_pct: Decimal | None = None
    payments: dict[str, list[Decimal]] | None = None


class DeductionIn(BaseModel):
    code: str
    amount: Decimal
    kind: str


class PayItem(BaseModel):
    employee_id: int
    hours: Decimal = Decimal(0)
    overtime_hours: Decimal = Decimal(0)
    bonus: Decimal = Decimal(0)
    deductions: list[DeductionIn] = []


class PayRunCreate(BaseModel):
    period_start: dt.date
    period_end: dt.date
    pay_date: dt.date
    items: list[PayItem] = []


class StubLineOut(ORM):
    kind: str
    code: str
    payer: str | None
    taxable_wages: Decimal | None
    hours: Decimal | None
    amount: Decimal
    rule_ref: str | None
    meta: dict


class StubOut(ORM):
    id: int
    employee_id: int
    pay_date: dt.date
    gross: Decimal
    fit_wages: Decimal
    fica_wages: Decimal
    net_pay: Decimal
    warnings: list[str]
    lines: list[StubLineOut]


class PayRunOut(ORM):
    id: int
    client_id: int
    period_start: dt.date
    period_end: dt.date
    pay_date: dt.date
    status: str
    journal_entry_id: int | None
    stubs: list[StubOut]


class JournalLineIn(BaseModel):
    account: str
    debit: Decimal = Decimal(0)
    credit: Decimal = Decimal(0)
    memo: str | None = None


class JournalEntryIn(BaseModel):
    entry_date: dt.date
    memo: str
    lines: list[JournalLineIn]


class DeadlineOut(ORM):
    id: int
    client_id: int
    kind: str
    jurisdiction: str
    period_label: str
    due_date: dt.date
    status: str
    description: str
