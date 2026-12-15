"""Plain data types for the payroll engine. No database, no I/O."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from cpa_tax.money import ZERO


class FilingStatus(StrEnum):
    SINGLE = "single"   # also married filing separately
    MFJ = "mfj"
    HOH = "hoh"


class PayFrequency(StrEnum):
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    SEMIMONTHLY = "semimonthly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    SEMIANNUAL = "semiannual"
    ANNUAL = "annual"
    DAILY = "daily"

    @property
    def periods_per_year(self) -> int:
        # Pub 15-T Worksheet 1A, Table 3
        return {
            "weekly": 52, "biweekly": 26, "semimonthly": 24, "monthly": 12,
            "quarterly": 4, "semiannual": 2, "annual": 1, "daily": 260,
        }[self.value]


@dataclass(frozen=True)
class FederalW4:
    """Federal Form W-4 as of the pay date. ``form_version`` is "2020" for
    the 2020-or-later form and "pre2020" for older forms with allowances."""

    filing_status: FilingStatus = FilingStatus.SINGLE
    form_version: str = "2020"
    step2_checkbox: bool = False
    dependents_credit: Decimal = ZERO      # Step 3, annual
    other_income: Decimal = ZERO           # Step 4(a), annual
    deductions: Decimal = ZERO             # Step 4(b), annual
    extra_withholding: Decimal = ZERO      # Step 4(c), per pay period
    allowances: int = 0                    # pre-2020 only
    exempt: bool = False


class DeductionKind(StrEnum):
    PRETAX_401K = "pretax_401k"   # reduces FIT wages only (W-2 box 12 code D)
    SECTION125 = "section125"     # cafeteria plan: reduces FIT, FICA, FUTA and SUI wages
    POSTTAX = "posttax"           # garnishments, Roth 401(k), etc.


@dataclass(frozen=True)
class Earning:
    code: str                      # "regular", "overtime", "bonus", ...
    amount: Decimal
    hours: Decimal = ZERO
    supplemental: bool = False     # bonuses, commissions: flat-rate federal withholding


@dataclass(frozen=True)
class Deduction:
    code: str
    amount: Decimal
    kind: DeductionKind


@dataclass(frozen=True)
class EmployerContext:
    """Client-level settings the engine needs."""

    work_state: str
    sui_rate: Decimal | None = None          # employer's assigned SUI rate; None = new-employer default
    state_employee_count: int = 0            # e.g. WA PFML small-employer test
    pfml_employer_opt_in: bool = False
    lni_employer_hourly: Decimal | None = None
    lni_employee_hourly: Decimal | None = None


@dataclass(frozen=True)
class PaycheckInput:
    pay_date: dt.date
    frequency: PayFrequency
    earnings: list[Earning]
    w4: FederalW4
    employer: EmployerContext
    deductions: list[Deduction] = field(default_factory=list)
    # Taxable wages already counted this calendar year, keyed by rule code
    # ("SS", "MEDICARE", "FUTA", "WA_SUI", ...), plus "FIT_SUPPLEMENTAL".
    ytd_wages: dict[str, Decimal] = field(default_factory=dict)
    exemptions: frozenset[str] = frozenset()   # rule codes the employee is exempt from


@dataclass(frozen=True)
class TaxLine:
    code: str
    name: str
    payer: str                 # employee | employer
    taxable_wages: Decimal
    amount: Decimal
    rule_ref: str              # e.g. "US/SS@2026-01-01"
    citations: tuple[str, ...] = ()


@dataclass
class Paycheck:
    pay_date: dt.date
    gross: Decimal
    fit_wages: Decimal
    fica_wages: Decimal
    earnings: list[Earning]
    deductions: list[Deduction]
    taxes: list[TaxLine]
    net_pay: Decimal
    warnings: list[str] = field(default_factory=list)

    def employee_taxes(self) -> list[TaxLine]:
        return [t for t in self.taxes if t.payer == "employee"]

    def employer_taxes(self) -> list[TaxLine]:
        return [t for t in self.taxes if t.payer == "employer"]

    def tax(self, code: str, payer: str = "employee") -> Decimal:
        return sum((t.amount for t in self.taxes if t.code == code and t.payer == payer), ZERO)
