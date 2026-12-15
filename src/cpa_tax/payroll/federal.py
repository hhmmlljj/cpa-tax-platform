"""Federal payroll taxes: income tax withholding (Pub 15-T), FICA, FUTA."""

from __future__ import annotations

from decimal import Decimal

from cpa_tax.money import ZERO, D, cents, clamp0
from cpa_tax.payroll.types import FederalW4, FilingStatus, PayFrequency
from cpa_tax.tax_rules.loader import ResolvedRule


def _annual_tentative(schedule: list[list], adjusted_annual_wage: Decimal) -> Decimal:
    """Worksheet 1A step 2: find the row where A <= wage, return C + (wage - A) * D."""
    row = None
    for r in schedule:
        if adjusted_annual_wage >= D(r[0]):
            row = r
    a, c, rate = D(row[0]), D(row[1]), D(row[2])
    return c + (adjusted_annual_wage - a) * rate


def withholding_regular(
    rule: ResolvedRule, w4: FederalW4, wages: Decimal, frequency: PayFrequency
) -> tuple[Decimal, list[str]]:
    """Pub 15-T Worksheet 1A, percentage method for automated payroll systems.

    Returns the withholding for the period (rounded to cents) and the
    worksheet lines, so a CPA can see how the number was reached.
    """
    p = rule.params
    if w4.exempt:
        return ZERO, ["W-4 claims exemption from withholding"]
    periods = D(frequency.periods_per_year)
    steps = []

    line_1c = wages * periods
    if w4.form_version == "2020":
        line_1e = line_1c + w4.other_income
        line_1g = ZERO if w4.step2_checkbox else D(
            p["line_1g"]["mfj" if w4.filing_status == FilingStatus.MFJ else "other"]
        )
        line_1h = w4.deductions + line_1g
        adjusted = clamp0(line_1e - line_1h)
        schedule_kind = "checkbox" if w4.step2_checkbox else "standard"
        status = w4.filing_status.value
        steps += [f"1c annualized wages {line_1c}", f"1g {line_1g}", f"1i adjusted annual wage {adjusted}"]
    else:
        # Pre-2020 W-4: allowances, married uses the MFJ table, single the single table.
        line_1k = D(w4.allowances) * D(p["allowance_amount"])
        adjusted = clamp0(line_1c - line_1k)
        schedule_kind = "standard"
        status = "mfj" if w4.filing_status == FilingStatus.MFJ else "single"
        steps += [f"1c annualized wages {line_1c}", f"1k allowances {line_1k}", f"1l adjusted annual wage {adjusted}"]

    annual = _annual_tentative(p["schedules"][schedule_kind][status], adjusted)
    per_period = annual / periods
    steps.append(f"2h tentative withholding {cents(per_period)} ({schedule_kind}/{status})")

    credit = w4.dependents_credit / periods if w4.form_version == "2020" else ZERO
    after_credit = clamp0(per_period - credit)
    total = after_credit + w4.extra_withholding
    steps.append(f"3c after Step 3 credits {cents(after_credit)}; 4b with Step 4(c) {cents(total)}")
    return cents(total), steps


def withholding_supplemental(rule: ResolvedRule, amount: Decimal, ytd_supplemental: Decimal) -> Decimal:
    """Optional flat-rate method (22%), mandatory 37% on supplemental wages over $1 million."""
    p = rule.params
    threshold = D(p["supplemental_mandatory_threshold"])
    below = clamp0(min(amount, threshold - ytd_supplemental))
    above = amount - below
    return cents(below * D(p["supplemental_flat_rate"]) + above * D(p["supplemental_mandatory_rate"]))


def capped_wages(wages: Decimal, ytd: Decimal, wage_base) -> Decimal:
    """Wages still under the annual wage base this period."""
    if wage_base is None:
        return wages
    return clamp0(min(wages, D(wage_base) - ytd))


def additional_medicare_wages(wages: Decimal, ytd: Decimal, threshold) -> Decimal:
    t = D(threshold)
    return clamp0(ytd + wages - t) - clamp0(ytd - t)
