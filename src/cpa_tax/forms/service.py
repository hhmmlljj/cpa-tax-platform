"""Year-end and quarterly forms built from approved pay stubs.

Every figure is a sum over PayStubLine rows, so each box can be traced back
to the stubs (and rule versions) that produced it.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax.db.models import Client, Employee, PayRun, PayStub, PayStubLine
from cpa_tax.money import ZERO, D, cents, clamp0
from cpa_tax.security.crypto import decrypt
from cpa_tax.tax_rules.loader import RuleBook, default_rulebook


def quarter_bounds(year: int, quarter: int) -> tuple[dt.date, dt.date]:
    start = dt.date(year, 3 * quarter - 2, 1)
    end_month = 3 * quarter
    end = (dt.date(year + (end_month == 12), end_month % 12 + 1, 1) - dt.timedelta(days=1))
    return start, end


def _stubs(session: Session, client: Client, start: dt.date, end: dt.date) -> list[PayStub]:
    q = (
        select(PayStub)
        .join(PayRun, PayRun.id == PayStub.pay_run_id)
        .where(PayRun.client_id == client.id, PayRun.status == "approved",
               PayStub.pay_date >= start, PayStub.pay_date <= end)
    )
    return list(session.scalars(q))


def _sum(lines: list[PayStubLine], code: str, payer: str | None = None, field: str = "amount") -> Decimal:
    return sum(
        (D(getattr(ln, field) or 0) for ln in lines
         if ln.code == code and ln.kind in ("tax", "deduction") and (payer is None or ln.payer == payer)),
        ZERO,
    )


def w2_for_year(session: Session, client: Client, year: int, reveal_ssn: bool = False) -> list[dict]:
    stubs = _stubs(session, client, dt.date(year, 1, 1), dt.date(year, 12, 31))
    by_emp: dict[int, list[PayStub]] = defaultdict(list)
    for s in stubs:
        by_emp[s.employee_id].append(s)
    out = []
    for emp_id, emp_stubs in sorted(by_emp.items()):
        emp = session.get(Employee, emp_id)
        lines = [ln for s in emp_stubs for ln in s.lines]
        k401 = sum((D(ln.amount) for ln in lines if ln.kind == "deduction" and ln.meta.get("kind") == "pretax_401k"), ZERO)
        state_items = defaultdict(lambda: ZERO)
        for ln in lines:
            if ln.kind == "tax" and ln.payer == "employee" and ln.code not in ("FIT", "SS", "MEDICARE", "ADDL_MEDICARE"):
                state_items[ln.code] += D(ln.amount)
        out.append({
            "employee_id": emp.id,
            "employee_name": f"{emp.first_name} {emp.last_name}",
            "ssn": decrypt(emp.ssn_encrypted) if reveal_ssn else f"XXX-XX-{emp.ssn_last4}",
            "box1_wages": cents(sum((D(s.fit_wages) for s in emp_stubs), ZERO)),
            "box2_federal_withheld": cents(_sum(lines, "FIT", "employee")),
            "box3_ss_wages": cents(_sum(lines, "SS", "employee", "taxable_wages")),
            "box4_ss_withheld": cents(_sum(lines, "SS", "employee")),
            "box5_medicare_wages": cents(sum((D(s.fica_wages) for s in emp_stubs), ZERO)),
            "box6_medicare_withheld": cents(_sum(lines, "MEDICARE", "employee") + _sum(lines, "ADDL_MEDICARE", "employee")),
            "box12": [{"code": "D", "amount": cents(k401)}] if k401 else [],
            "box14_other": {k: cents(v) for k, v in sorted(state_items.items())},
            "box15_state": emp.work_state,
            "box16_state_wages": None,     # launch states have no state income tax
            "box17_state_income_tax": None,
            "stub_ids": [s.id for s in emp_stubs],
        })
    return out


def w3_for_year(session: Session, client: Client, year: int) -> dict:
    w2s = w2_for_year(session, client, year)
    total = lambda k: cents(sum((w[k] for w in w2s), ZERO))  # noqa: E731
    return {
        "year": year,
        "client": client.legal_name,
        "box_c_total_w2s": len(w2s),
        "box1_wages": total("box1_wages"),
        "box2_federal_withheld": total("box2_federal_withheld"),
        "box3_ss_wages": total("box3_ss_wages"),
        "box4_ss_withheld": total("box4_ss_withheld"),
        "box5_medicare_wages": total("box5_medicare_wages"),
        "box6_medicare_withheld": total("box6_medicare_withheld"),
        "box12a_deferred_comp": cents(sum((b["amount"] for w in w2s for b in w["box12"]), ZERO)),
    }


def form_941(session: Session, client: Client, year: int, quarter: int, rulebook: RuleBook | None = None) -> dict:
    book = rulebook or default_rulebook()
    start, end = quarter_bounds(year, quarter)
    stubs = _stubs(session, client, start, end)
    lines = [ln for s in stubs for ln in s.lines]

    twelfth = dt.date(year, 3 * quarter, 12)
    line1 = len({s.employee_id for s in stubs if s.pay_run.period_start <= twelfth <= s.pay_run.period_end})
    ss = book.get("SS", end).params
    med = book.get("MEDICARE", end).params
    addl = book.get("ADDL_MEDICARE", end).params
    ss_rate = D(ss["employee_rate"]) + D(ss["employer_rate"])
    med_rate = D(med["employee_rate"]) + D(med["employer_rate"])

    line2 = cents(sum((D(s.fit_wages) for s in stubs), ZERO))
    line3 = cents(_sum(lines, "FIT", "employee"))
    ss_wages = cents(_sum(lines, "SS", "employee", "taxable_wages"))
    med_wages = cents(sum((D(s.fica_wages) for s in stubs), ZERO))
    addl_wages = cents(_sum(lines, "ADDL_MEDICARE", "employee", "taxable_wages"))
    line5a = cents(ss_wages * ss_rate)
    line5c = cents(med_wages * med_rate)
    line5d = cents(addl_wages * D(addl["employee_rate"]))
    line5e = line5a + line5c + line5d
    line6 = line3 + line5e
    actual_fica = cents(_sum(lines, "SS") + _sum(lines, "MEDICARE") + _sum(lines, "ADDL_MEDICARE"))
    line7 = actual_fica - line5e       # fractions of cents
    line10 = line6 + line7

    monthly = defaultdict(lambda: ZERO)
    for s in stubs:
        liability = sum((D(ln.amount) for ln in s.lines if ln.kind == "tax"
                         and ln.code in ("FIT", "SS", "MEDICARE", "ADDL_MEDICARE")), ZERO)
        monthly[s.pay_date.month - 3 * (quarter - 1)] += liability
    return {
        "year": year, "quarter": quarter,
        "line1_employees": line1,
        "line2_wages": line2,
        "line3_federal_withheld": line3,
        "line5a_ss_wages": ss_wages, "line5a_tax": line5a,
        "line5c_medicare_wages": med_wages, "line5c_tax": line5c,
        "line5d_addl_medicare_wages": addl_wages, "line5d_tax": line5d,
        "line5e_total": line5e,
        "line6_total_before_adjustments": line6,
        "line7_fractions_of_cents": line7,
        "line10_total_after_adjustments": line10,
        "line12_total_after_credits": line10,
        "line16_monthly_liability": {f"month{m}": cents(monthly[m]) for m in (1, 2, 3)},
        "stub_count": len(stubs),
    }


def state_quarterly_wage_report(session: Session, client: Client, state: str, year: int, quarter: int) -> dict:
    """Generic state quarterly wage detail (SUI, PFML): per-employee gross
    wages and taxable wages per state rule code, plus amounts by payer."""
    start, end = quarter_bounds(year, quarter)
    stubs = [s for s in _stubs(session, client, start, end) if s.inputs.get("work_state") == state]
    per_emp: dict[int, dict] = {}
    totals: dict[str, dict] = {}
    for s in stubs:
        row = per_emp.setdefault(s.employee_id, {"employee_id": s.employee_id, "gross_wages": ZERO, "taxable_wages": {}})
        row["gross_wages"] += D(s.gross)
        seen: set[str] = set()
        for ln in s.lines:
            if ln.kind != "tax" or not ln.code.startswith(f"{state}_"):
                continue
            t = totals.setdefault(ln.code, {"taxable_wages": ZERO, "employee": ZERO, "employer": ZERO})
            t[ln.payer] += D(ln.amount)
            if ln.code not in seen:   # employee and employer lines share the same wage base
                seen.add(ln.code)
                t["taxable_wages"] += D(ln.taxable_wages)
                row["taxable_wages"][ln.code] = row["taxable_wages"].get(ln.code, ZERO) + D(ln.taxable_wages)
    return {"state": state, "year": year, "quarter": quarter,
            "employees": list(per_emp.values()), "totals": totals}


def nv_modified_business_tax(session: Session, client: Client, year: int, quarter: int,
                             health_benefits_paid: Decimal = ZERO, rulebook: RuleBook | None = None) -> dict:
    book = rulebook or default_rulebook()
    start, end = quarter_bounds(year, quarter)
    stubs = [s for s in _stubs(session, client, start, end) if s.inputs.get("work_state") == "NV"]
    p = book.get("NV_MBT", end)
    gross = cents(sum((D(s.gross) for s in stubs), ZERO))
    taxable = clamp0(gross - D(health_benefits_paid) - D(p.params["quarterly_exemption"]))
    return {
        "year": year, "quarter": quarter, "gross_wages": gross,
        "health_benefits_deduction": cents(health_benefits_paid),
        "taxable_wages": cents(taxable),
        "tax_due": cents(taxable * D(p.params["employer_rate"])),
        "rule_ref": p.ref,
    }
