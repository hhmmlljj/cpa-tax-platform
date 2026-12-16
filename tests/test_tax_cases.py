"""Runs every YAML case in tests/tax_cases through the payroll engine."""

import datetime as dt
from pathlib import Path

import pytest
import yaml

from cpa_tax.money import D
from cpa_tax.payroll import (
    Deduction,
    DeductionKind,
    Earning,
    EmployerContext,
    FederalW4,
    FilingStatus,
    PaycheckInput,
    PayFrequency,
    calculate_paycheck,
)

CASES = []
for path in sorted((Path(__file__).parent / "tax_cases").glob("*.yaml")):
    for case in yaml.safe_load(path.read_text()):
        CASES.append(pytest.param(case, id=f"{path.stem}: {case['name']}"))


def build_input(i: dict) -> PaycheckInput:
    w4 = dict(i.get("w4", {}))
    if "filing_status" in w4:
        w4["filing_status"] = FilingStatus(w4["filing_status"])
    for k in ("dependents_credit", "other_income", "deductions", "extra_withholding"):
        if k in w4:
            w4[k] = D(w4[k])
    emp = {k: (D(v) if k != "state_employee_count" else v) for k, v in i.get("employer", {}).items()}
    pay_date = i["pay_date"] if isinstance(i["pay_date"], dt.date) else dt.date.fromisoformat(i["pay_date"])
    return PaycheckInput(
        pay_date=pay_date,
        frequency=PayFrequency(i["frequency"]),
        earnings=[Earning(e["code"], D(e["amount"]), D(e.get("hours", "0")), e.get("supplemental", False))
                  for e in i["earnings"]],
        w4=FederalW4(**w4),
        employer=EmployerContext(work_state=i["work_state"], **emp),
        deductions=[Deduction(d["code"], D(d["amount"]), DeductionKind(d["kind"])) for d in i.get("deductions", [])],
        ytd_wages={k: D(v) for k, v in i.get("ytd_wages", {}).items()},
        exemptions=frozenset(i.get("exemptions", [])),
    )


@pytest.mark.parametrize("case", CASES)
def test_case(case):
    pc = calculate_paycheck(build_input(case["input"]))
    lines = {(t.code, t.payer): t.amount for t in pc.taxes}
    for key, expected in case["expect"].items():
        if key == "net_pay":
            assert pc.net_pay == D(expected), f"net pay {pc.net_pay} != {expected}"
            continue
        code, _, payer = key.partition("/")
        payer = payer or "employee"
        actual = lines.get((code, payer))
        if expected is None:
            assert actual is None, f"{key} should not be charged, got {actual}"
        else:
            assert actual == D(expected), f"{key}: {actual} != {expected}"
