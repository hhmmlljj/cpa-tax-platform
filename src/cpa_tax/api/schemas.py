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
    ein: str
    home_state: str
    deposit_schedule: str = "monthly"
    state_accounts: list[StateAccountIn] = []


class ClientOut(ORM):
    id: int
    legal_name: str
    ein_last4: str
    home_state: str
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
    exemptions: list[str]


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
