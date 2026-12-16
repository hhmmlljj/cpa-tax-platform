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
    line1 = len({s.employee_id for s in stubs if s.pay_run.period_start <= twelfth <= s.pay_run.period_end and D(s.gross) > 0})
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


def form_940(session: Session, client: Client, year: int, rulebook: RuleBook | None = None) -> dict:
    """Annual FUTA return. Lines follow Form 940: 3 total payments, 4 exempt
    payments (cafeteria plan), 5 payments over the $7,000 base, 7 taxable FUTA
    wages, 8 tax, 12 total, 16 quarterly liability. Launch states have no
    credit reduction, so lines 9-11 are zero."""
    book = rulebook or default_rulebook()
    stubs = _stubs(session, client, dt.date(year, 1, 1), dt.date(year, 12, 31))
    line3 = cents(sum((D(s.gross) for s in stubs), ZERO))
    line4 = cents(sum((D(s.gross) - D(s.fica_wages) for s in stubs), ZERO))
    line7 = cents(sum((D(ln.taxable_wages or 0) for s in stubs for ln in s.lines
                       if ln.kind == "tax" and ln.code == "FUTA"), ZERO))
    line5 = line3 - line4 - line7
    rate = D(book.get("FUTA", dt.date(year, 12, 31)).params["employer_rate"])
    line8 = cents(line7 * rate)
    # Line 16 by quarter from taxable wages x rate; any rounding difference goes
    # to the last quarter with liability, because line 17 must equal line 12.
    q_wages = defaultdict(lambda: ZERO)
    for s in stubs:
        q_wages[(s.pay_date.month - 1) // 3 + 1] += sum(
            (D(ln.taxable_wages or 0) for ln in s.lines if ln.kind == "tax" and ln.code == "FUTA"), ZERO)
    quarterly = {q: cents(q_wages[q] * rate) for q in (1, 2, 3, 4)}
    last = max((q for q in quarterly if quarterly[q] > 0), default=None)
    if last is not None:
        quarterly[last] += line8 - sum(quarterly.values(), ZERO)
    states = sorted({s.inputs.get("work_state") for s in stubs if s.inputs.get("work_state")})
    # Deposit rule: deposit by the last day of the month after any quarter in
    # which undeposited FUTA tax exceeds $500 (Form 940 instructions).
    deposits, carry = [], ZERO
    for q in (1, 2, 3, 4):
        carry += cents(quarterly[q])
        if carry > 500:
            deposits.append({"quarter": q, "amount": carry})
            carry = ZERO
    return {
        "year": year, "line1a_state": states[0] if len(states) == 1 else None,
        "line1b_multi_state": len(states) > 1, "states": states,
        "line3_total_payments": line3, "line4_exempt_payments": line4,
        "line5_over_wage_base": line5, "line6_subtotal": line4 + line5,
        "line7_taxable_futa_wages": line7, "line8_tax": line8,
        "line9_10_11_adjustments": ZERO, "line12_total_tax": line8,
        "line16_quarterly_liability": {f"q{q}": cents(quarterly[q]) for q in (1, 2, 3, 4)},
        "line17_total_liability": cents(sum(quarterly.values(), ZERO)),
        "deposits_required": deposits, "pay_with_return": carry, "stub_count": len(stubs),
    }


def federal_deposit(session: Session, client: Client, period_label: str) -> dict:
    """Federal tax deposit for one FED_DEPOSIT deadline: monthly ("2026-03")
    or semiweekly ("2026-03-06 payday")."""
    if period_label.endswith("payday"):
        day = dt.date.fromisoformat(period_label.split()[0])
        start = end = day
    else:
        y, m = (int(x) for x in period_label.split("-"))
        start = dt.date(y, m, 1)
        end = (dt.date(y + (m == 12), m % 12 + 1, 1)) - dt.timedelta(days=1)
    stubs = _stubs(session, client, start, end)
    by_day: dict[dt.date, dict] = {}
    for s in stubs:
        row = by_day.setdefault(s.pay_date, {"pay_date": s.pay_date, "wages": ZERO, "fit": ZERO,
                                             "ss": ZERO, "medicare": ZERO, "total": ZERO})
        row["wages"] += D(s.gross)
        for ln in s.lines:
            if ln.kind != "tax":
                continue
            key = {"FIT": "fit", "SS": "ss", "MEDICARE": "medicare", "ADDL_MEDICARE": "medicare"}.get(ln.code)
            if key:
                row[key] += D(ln.amount)
                row["total"] += D(ln.amount)
    rows = [by_day[d] for d in sorted(by_day)]
    total = cents(sum((r["total"] for r in rows), ZERO))
    return {"period_label": period_label, "start": start, "end": end, "rows": rows,
            "fit": cents(sum((r["fit"] for r in rows), ZERO)), "ss": cents(sum((r["ss"] for r in rows), ZERO)),
            "medicare": cents(sum((r["medicare"] for r in rows), ZERO)), "total": total,
            "tax_form": "941", "tax_period": f"{start.year} Q{(start.month - 1) // 3 + 1}"}
