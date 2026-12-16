import datetime as dt

from cpa_tax.deadlines import calendar as cal


def test_2026_holidays():
    h = cal.legal_holidays(2026)
    assert dt.date(2026, 1, 19) in h        # MLK Day
    assert dt.date(2026, 7, 3) in h         # July 4 is a Saturday, observed Friday
    assert dt.date(2026, 11, 26) in h       # Thanksgiving
    assert dt.date(2026, 4, 16) in h        # DC Emancipation Day


def test_941_due_dates_roll_past_weekends():
    due = {d.period_label: d.due_date for d in cal.federal_filings(2026) if d.kind == "941"}
    assert due["2026-Q1"] == dt.date(2026, 4, 30)
    assert due["2026-Q2"] == dt.date(2026, 7, 31)
    assert due["2026-Q3"] == dt.date(2026, 11, 2)    # Oct 31 2026 is a Saturday
    assert due["2026-Q4"] == dt.date(2027, 2, 1)     # Jan 31 2027 is a Sunday


def test_w2_and_940_due_dates():
    due = {d.kind: d.due_date for d in cal.federal_filings(2026)}
    assert due["W-2"] == due["940"] == dt.date(2027, 2, 1)


def test_monthly_deposit_is_15th_of_next_month():
    assert cal.federal_deposit_due(dt.date(2026, 1, 30), "monthly") == dt.date(2026, 2, 17)   # Feb 15 Sun, 16 Presidents Day
    assert cal.federal_deposit_due(dt.date(2026, 12, 31), "monthly") == dt.date(2027, 1, 15)


def test_semiweekly_deposits():
    assert cal.federal_deposit_due(dt.date(2026, 6, 5), "semiweekly") == dt.date(2026, 6, 10)   # Fri -> Wed
    assert cal.federal_deposit_due(dt.date(2026, 6, 2), "semiweekly") == dt.date(2026, 6, 5)    # Tue -> Fri
    assert cal.federal_deposit_due(dt.date(2026, 6, 3), "semiweekly") == dt.date(2026, 6, 10)   # Wed -> next Wed
    # Fri Jul 3 2026 is the observed holiday, so a Tue Jun 30 payday rolls to Mon Jul 6
    assert cal.federal_deposit_due(dt.date(2026, 6, 30), "semiweekly") == dt.date(2026, 7, 6)


def test_state_quarterly_reports():
    wa = cal.state_filings("WA", 2026)
    assert {d.kind for d in wa} == {"WA_SUI", "WA_PFML", "WA_LNI"}
    assert all(d.jurisdiction == "WA" for d in wa)
    nv = {(d.kind, d.period_label): d.due_date for d in cal.state_filings("NV", 2026)}
    assert nv[("NV_MBT", "2026-Q3")] == dt.date(2026, 11, 2)
