"""Taxes the business owner pays personally: self-employment tax and
quarterly estimated tax. Pure functions over rule data."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from cpa_tax.deadlines.calendar import estimated_tax_due_dates
from cpa_tax.money import ZERO, D, cents, clamp0
from cpa_tax.tax_rules.loader import RuleBook, default_rulebook

# Entity types whose owners pay SE tax on business profit. S-corp owners are
# paid through payroll instead; C-corp profit is taxed at the corporation.
SE_ENTITIES = {"sole_prop", "single_member_llc", "partnership"}


@dataclass(frozen=True)
class SelfEmploymentTax:
    net_profit: Decimal
    net_earnings: Decimal
    ss_taxable: Decimal
    ss_tax: Decimal
    medicare_tax: Decimal
    total: Decimal
    deductible_half: Decimal
    addl_medicare_estimate: Decimal
    rule_ref: str


def self_employment_tax(net_profit: Decimal, year: int, w2_ss_wages: Decimal = ZERO,
                        filing_status: str = "single", rulebook: RuleBook | None = None) -> SelfEmploymentTax:
    """Schedule SE, short version, for one owner's share of profit."""
    book = rulebook or default_rulebook()
    r = book.get("SE_TAX", dt.date(year, 12, 31))
    p = r.params
    net_earnings = cents(clamp0(D(net_profit)) * D(p["net_earnings_factor"]))
    if net_earnings < D(p["minimum_net_earnings"]):
        z = ZERO
        return SelfEmploymentTax(cents(net_profit), net_earnings, z, z, z, z, z, z, r.ref)
    ss_room = clamp0(D(p["ss_wage_base"]) - D(w2_ss_wages))
    ss_taxable = min(net_earnings, ss_room)
    ss_tax = cents(ss_taxable * D(p["ss_rate"]))
    medicare = cents(net_earnings * D(p["medicare_rate"]))
    total = ss_tax + medicare
    threshold = D(p["addl_medicare_threshold"].get(filing_status, p["addl_medicare_threshold"]["single"]))
    addl = cents(clamp0(net_earnings + D(w2_ss_wages) - max(threshold, D(w2_ss_wages))) * D(p["addl_medicare_rate"]))
    return SelfEmploymentTax(cents(net_profit), net_earnings, cents(ss_taxable), ss_tax, medicare, total,
                             cents(total / 2), addl, r.ref)


@dataclass(frozen=True)
class Installment:
    number: int
    due: dt.date
    amount: Decimal
    paid: Decimal


@dataclass(frozen=True)
class EstimatedTaxPlan:
    year: int
    required_annual: Decimal
    basis: str
    installments: list[Installment]
    rule_ref: str


def safe_harbor_plan(year: int, prior_year_tax: Decimal, prior_year_agi: Decimal, filing_status: str = "single",
                     current_year_tax_estimate: Decimal | None = None, withholding: Decimal = ZERO,
                     paid: list[Decimal] | None = None, rulebook: RuleBook | None = None) -> EstimatedTaxPlan:
    """Form 1040-ES safe harbor: the smaller of 90% of this year's tax (when an
    estimate is given) or 100%/110% of last year's, less expected withholding,
    split into four equal installments."""
    book = rulebook or default_rulebook()
    r = book.get("ESTIMATED_TAX", dt.date(year, 1, 1))
    p = r.params
    high = D(prior_year_agi) > D(p["high_income_agi"].get(filing_status, p["high_income_agi"]["single"]))
    prior_pct = D(p["prior_year_pct_high_income"] if high else p["prior_year_pct"])
    prior_basis = cents(D(prior_year_tax) * prior_pct)
    basis = f"{int(prior_pct * 100)}% of last year's tax"
    required = prior_basis
    if current_year_tax_estimate is not None:
        current_basis = cents(D(current_year_tax_estimate) * D(p["current_year_pct"]))
        if current_basis < required:
            required, basis = current_basis, "90% of this year's estimated tax"
    required = clamp0(required - D(withholding))
    if required < D(p["penalty_floor"]) and D(prior_year_tax) < D(p["penalty_floor"]):
        basis += " (under $1,000: no estimated payments required)"
    paid = (paid or []) + [ZERO] * 4
    quarter = cents(required / 4)
    amounts = [quarter, quarter, quarter, required - quarter * 3]
    installments = [Installment(i + 1, due, amounts[i], cents(paid[i]))
                    for i, due in enumerate(estimated_tax_due_dates(year))]
    return EstimatedTaxPlan(year, required, basis, installments, r.ref)
