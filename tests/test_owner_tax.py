import datetime as dt
from decimal import Decimal as D

from cpa_tax.deadlines import calendar as cal
from cpa_tax.owner_tax import safe_harbor_plan, self_employment_tax


def test_se_tax_worked_example():
    """96,400 x 92.35% = 89,025.40; x 12.4% = 11,039.15; x 2.9% = 2,581.74."""
    se = self_employment_tax(D("96400"), 2026)
    assert se.net_earnings == D("89025.40")
    assert se.ss_tax == D("11039.15")
    assert se.medicare_tax == D("2581.74")
    assert se.total == D("13620.89")
    assert se.deductible_half == D("6810.45")
    assert se.addl_medicare_estimate == D("0.00")


def test_se_tax_social_security_part_stops_at_wage_base():
    # 2026 base 184,500 less 150,000 of W-2 wages leaves 34,500 for SE Social Security
    se = self_employment_tax(D("100000"), 2026, w2_ss_wages=D("150000"))
    assert se.ss_taxable == D("34500.00")
    assert se.ss_tax == D("4278.00")


def test_se_tax_under_400_is_zero():
    assert self_employment_tax(D("400"), 2026).total == D("0")


def test_safe_harbor_100_and_110_percent():
    plan = safe_harbor_plan(2026, D("18200"), D("120000"))
    assert plan.required_annual == D("18200.00")
    assert [i.amount for i in plan.installments] == [D("4550.00")] * 4
    assert [i.due for i in plan.installments] == [dt.date(2026, 4, 15), dt.date(2026, 6, 15),
                                                   dt.date(2026, 9, 15), dt.date(2027, 1, 15)]
    high = safe_harbor_plan(2026, D("18200"), D("160000"))
    assert high.required_annual == D("20020.00") and "110%" in high.basis


def test_safe_harbor_uses_90_percent_of_current_year_when_lower():
    plan = safe_harbor_plan(2026, D("18200"), D("120000"), current_year_tax_estimate=D("10000"))
    assert plan.required_annual == D("9000.00") and plan.basis.startswith("90%")


def test_entity_return_due_dates():
    def due(entity):
        return {d.kind: d.due_date for d in cal.business_filings(entity, 2026)}
    assert due("s_corp")["1120-S"] == dt.date(2027, 3, 15)
    assert due("partnership")["1065"] == dt.date(2027, 3, 15)
    assert due("single_member_llc")["1040"] == dt.date(2027, 4, 15)
    assert due("c_corp")["1120"] == dt.date(2027, 4, 15)
    corp_est = [d.due_date for d in cal.business_filings("c_corp", 2026) if d.kind == "1120-W"]
    assert corp_est == [dt.date(2026, 4, 15), dt.date(2026, 6, 15), dt.date(2026, 9, 15), dt.date(2026, 12, 15)]
    fy = {d.kind: d.due_date for d in cal.business_filings("s_corp", 2027, fye_month=6)}
    assert fy["1120-S"] == dt.date(2027, 9, 15)


def test_1099_nec_due_date():
    d = {x.kind: x.due_date for x in cal.information_returns(2026, backup_withholding=True)}
    assert d["1099-NEC"] == d["945"] == dt.date(2027, 2, 1)
