"""Paycheck calculation. A pure function: same input, same output, no I/O.

Order (from the MVP plan):
gross -> pre-tax deductions -> Social Security and Medicare (YTD caps)
-> federal withholding (Pub 15-T) -> state items -> post-tax deductions -> net.
Employer-side SS, Medicare, FUTA and state contributions are computed alongside.
"""

from __future__ import annotations

from decimal import Decimal

from cpa_tax.money import ZERO, D, cents, clamp0
from cpa_tax.payroll import federal
from cpa_tax.payroll.types import DeductionKind, Paycheck, PaycheckInput, TaxLine
from cpa_tax.tax_rules.loader import ResolvedRule, RuleBook, default_rulebook

SUPPORTED_STATES = {"AK", "FL", "NH", "NV", "SD", "TN", "TX", "WA", "WY"}


class UnsupportedState(ValueError):
    pass


def _line(r: ResolvedRule, payer: str, taxable: Decimal, amount: Decimal) -> TaxLine:
    return TaxLine(
        code=r.rule.code,
        name=r.rule.name,
        payer=payer,
        taxable_wages=cents(taxable),
        amount=cents(amount),
        rule_ref=r.ref,
        citations=tuple(c.url for c in r.version.citations),
    )


def calculate_paycheck(inp: PaycheckInput, rulebook: RuleBook | None = None) -> Paycheck:
    book = rulebook or default_rulebook()
    on = inp.pay_date
    state = inp.employer.work_state
    if state not in SUPPORTED_STATES:
        raise UnsupportedState(f"{state} is not supported yet; launch states are {sorted(SUPPORTED_STATES)}")

    gross = sum((e.amount for e in inp.earnings), ZERO)
    supplemental = sum((e.amount for e in inp.earnings if e.supplemental), ZERO)
    hours = sum((e.hours for e in inp.earnings), ZERO)
    pre_401k = sum((d.amount for d in inp.deductions if d.kind == DeductionKind.PRETAX_401K), ZERO)
    s125 = sum((d.amount for d in inp.deductions if d.kind == DeductionKind.SECTION125), ZERO)
    posttax = sum((d.amount for d in inp.deductions if d.kind == DeductionKind.POSTTAX), ZERO)

    fit_wages = clamp0(gross - pre_401k - s125)
    fica_wages = clamp0(gross - s125)   # 401(k) deferrals stay in FICA/FUTA wages
    unemployment_wages = fica_wages      # launch states follow FUTA wage definitions for cafeteria plans
    ytd = {k: D(v) for k, v in inp.ytd_wages.items()}
    lines: list[TaxLine] = []
    warnings: list[str] = []

    # Social Security and Medicare
    ss = book.get("SS", on)
    ss_taxable = federal.capped_wages(fica_wages, ytd.get("SS", ZERO), ss.params["wage_base"])
    lines.append(_line(ss, "employee", ss_taxable, ss_taxable * D(ss.params["employee_rate"])))
    lines.append(_line(ss, "employer", ss_taxable, ss_taxable * D(ss.params["employer_rate"])))
    med = book.get("MEDICARE", on)
    lines.append(_line(med, "employee", fica_wages, fica_wages * D(med.params["employee_rate"])))
    lines.append(_line(med, "employer", fica_wages, fica_wages * D(med.params["employer_rate"])))
    addl = book.get("ADDL_MEDICARE", on)
    addl_taxable = federal.additional_medicare_wages(fica_wages, ytd.get("MEDICARE", ZERO), addl.params["threshold"])
    if addl_taxable > ZERO:
        lines.append(_line(addl, "employee", addl_taxable, addl_taxable * D(addl.params["employee_rate"])))

    # Federal income tax withholding: regular wages by Worksheet 1A, supplemental at the flat rate
    fit = book.get("FIT", on)
    fit_supp_wages = min(supplemental, fit_wages)
    fit_regular_wages = fit_wages - fit_supp_wages
    regular_wh, _steps = federal.withholding_regular(fit, inp.w4, fit_regular_wages, inp.frequency)
    supp_wh = ZERO
    if fit_supp_wages > ZERO and not inp.w4.exempt:
        supp_wh = federal.withholding_supplemental(fit, fit_supp_wages, ytd.get("FIT_SUPPLEMENTAL", ZERO))
    lines.append(_line(fit, "employee", fit_wages, regular_wh + supp_wh))

    # FUTA
    futa = book.get("FUTA", on)
    futa_taxable = federal.capped_wages(unemployment_wages, ytd.get("FUTA", ZERO), futa.params["wage_base"])
    lines.append(_line(futa, "employer", futa_taxable, futa_taxable * D(futa.params["employer_rate"])))

    # State items for the work state
    for rule in book.for_jurisdiction(state):
        if rule.exemptible and rule.code in inp.exemptions:
            continue
        try:
            r = book.get(rule.code, on)
        except LookupError:
            warnings.append(f"{rule.code}: no rule version effective on {on}")
            continue
        p = r.params
        if rule.method == "percent_capped":
            taxable = federal.capped_wages(unemployment_wages, ytd.get(rule.code, ZERO), p.get("wage_base"))
            if "employee_rate" in p:
                lines.append(_line(r, "employee", taxable, taxable * D(p["employee_rate"])))
            if "employer_rate" in p:
                rate = D(p["employer_rate"])
                if rule.rate_source == "client" and inp.employer.sui_rate is not None:
                    rate = inp.employer.sui_rate
                elif rule.rate_source == "client":
                    warnings.append(f"{rule.code}: no assigned rate on file, used default {rate}")
                lines.append(_line(r, "employer", taxable, taxable * rate))
        elif rule.method == "percent_split":
            taxable = federal.capped_wages(fica_wages, ytd.get(rule.code, ZERO), p.get("wage_base"))
            premium = taxable * D(p["total_rate"])
            lines.append(_line(r, "employee", taxable, premium * D(p["employee_share"])))
            small = inp.employer.state_employee_count < int(p.get("small_employer_threshold", 0))
            if not small or inp.employer.pfml_employer_opt_in:
                lines.append(_line(r, "employer", taxable, premium * D(p["employer_share"])))
        elif rule.method == "hourly":
            emp, ee = inp.employer.lni_employer_hourly, inp.employer.lni_employee_hourly
            if emp is None and ee is None:
                warnings.append(f"{rule.code}: hourly rates not configured for this client, skipped")
                continue
            if ee:
                lines.append(_line(r, "employee", hours, hours * ee))
            if emp:
                lines.append(_line(r, "employer", hours, hours * emp))
        elif rule.method == "quarterly_excess":
            continue   # computed on quarterly totals, not per paycheck
        else:
            raise NotImplementedError(f"{rule.code}: method {rule.method}")

    employee_tax = sum((t.amount for t in lines if t.payer == "employee"), ZERO)
    net = cents(gross - pre_401k - s125 - employee_tax - posttax)
    if net < ZERO:
        warnings.append("net pay is negative: deductions exceed wages")
    return Paycheck(
        pay_date=on,
        gross=cents(gross),
        fit_wages=cents(fit_wages),
        fica_wages=cents(fica_wages),
        earnings=list(inp.earnings),
        deductions=list(inp.deductions),
        taxes=lines,
        net_pay=net,
        warnings=warnings,
    )
