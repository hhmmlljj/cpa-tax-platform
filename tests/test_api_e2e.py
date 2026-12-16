"""End to end through the HTTP API: firm signup -> clients -> employees ->
a full year of payroll -> ledger -> W-2/W-3/941 -> deadlines and reminders."""

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from cpa_tax.api.app import app

D = Decimal


@pytest.fixture(scope="module")
def api():
    with TestClient(app) as c:
        yield c


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def biweekly_paydays(year):
    d = dt.date(year, 1, 9)
    while d.year == year:
        yield d
        d += dt.timedelta(days=14)


@pytest.fixture(scope="module")
def world(api):
    r = api.post("/firms", json={"firm_name": "Chen & Park CPAs", "admin_email": "admin@chenpark.test", "admin_name": "Admin"})
    assert r.status_code == 201, r.text
    h = auth(r.json()["api_token"])

    tx = api.post("/clients", headers=h, json={
        "legal_name": "Lone Star Cafe LLC", "ein": "12-3456789", "home_state": "TX",
        "deposit_schedule": "semiweekly",
        "state_accounts": [{"state": "TX", "sui_account_number": "99-123456-7", "sui_rate": "0.0150"}],
    })
    assert tx.status_code == 201, tx.text
    tx = tx.json()

    high = api.post(f"/clients/{tx['id']}/employees", headers=h, json={
        "first_name": "Maria", "last_name": "Lopez", "ssn": "123-45-6789", "work_state": "TX",
        "pay_type": "salary", "pay_rate": "8000", "pay_frequency": "biweekly", "hire_date": "2025-06-01",
        "w4": {"filing_status": "mfj"},
    }).json()
    hourly = api.post(f"/clients/{tx['id']}/employees", headers=h, json={
        "first_name": "Sam", "last_name": "Nguyen", "ssn": "987-65-4321", "work_state": "TX",
        "pay_type": "hourly", "pay_rate": "22.50", "pay_frequency": "biweekly", "hire_date": "2026-01-01",
        "w4": {"filing_status": "single"},
    }).json()
    # Sam files a new W-4 in July: extra $20 per paycheck from then on
    r = api.post(f"/employees/{hourly['id']}/w4", headers=h,
                 json={"effective_from": "2026-07-01", "w4": {"filing_status": "single", "extra_withholding": "20"}})
    assert r.status_code == 201, r.text

    runs = []
    for payday in biweekly_paydays(2026):
        end = payday - dt.timedelta(days=5)
        body = {
            "period_start": (end - dt.timedelta(days=13)).isoformat(), "period_end": end.isoformat(),
            "pay_date": payday.isoformat(),
            "items": [
                {"employee_id": high["id"], "deductions": [{"code": "401k", "amount": "500", "kind": "pretax_401k"}]},
                {"employee_id": hourly["id"], "hours": "80", "overtime_hours": "4"},
            ],
        }
        if payday == dt.date(2026, 12, 18):
            body["items"][1]["bonus"] = "1000"
        r = api.post(f"/clients/{tx['id']}/pay-runs", headers=h, json=body)
        assert r.status_code == 201, r.text
        r = api.post(f"/pay-runs/{r.json()['id']}/approve", headers=h)
        assert r.status_code == 200, r.text
        runs.append(r.json())
    return {"h": h, "tx": tx, "high": high, "hourly": hourly, "runs": runs}


def stub_for(run, emp_id):
    return next(s for s in run["stubs"] if s["employee_id"] == emp_id)


def line(stub, code, payer="employee"):
    return next((D(ln["amount"]) for ln in stub["lines"] if ln["code"] == code and ln["payer"] == payer), None)


def test_ran_a_full_year(world):
    assert len(world["runs"]) == 26
    assert all(r["status"] == "approved" and r["journal_entry_id"] for r in world["runs"])


def test_every_tax_line_cites_its_rule(world):
    for ln in world["runs"][0]["stubs"][0]["lines"]:
        if ln["kind"] == "tax":
            assert ln["rule_ref"].endswith("@2026-01-01") and ln["meta"]["citations"]


def test_social_security_caps_mid_year(world):
    """8,000 x 26 = 208,000 > 184,500: SS stops in pay 24, Additional Medicare starts in pay 26."""
    emp = world["high"]["id"]
    ss = [line(stub_for(r, emp), "SS") for r in world["runs"]]
    assert ss[:23] == [D("496.00")] * 23
    assert ss[23] == D("31.00")                         # 184,500 - 23 x 8,000 = 500 left x 6.2%
    assert ss[24:] == [D("0.00"), D("0.00")]
    addl = [line(stub_for(r, emp), "ADDL_MEDICARE") for r in world["runs"]]
    assert addl[:25] == [None] * 25
    assert addl[25] == D("72.00")                       # 208,000 - 200,000 = 8,000 x 0.9%


def test_w4_change_applies_from_its_effective_date(world):
    emp = world["hourly"]["id"]
    before = next(r for r in world["runs"] if r["pay_date"] == "2026-06-26")
    after = next(r for r in world["runs"] if r["pay_date"] == "2026-07-10")
    assert line(stub_for(after, emp), "FIT") - line(stub_for(before, emp), "FIT") == D("20.00")


def test_w2_and_w3(api, world):
    h, cid = world["h"], world["tx"]["id"]
    w2 = {w["employee_id"]: w for w in api.get(f"/clients/{cid}/forms/w2/2026", headers=h).json()}
    m = w2[world["high"]["id"]]
    assert D(m["box1_wages"]) == D("195000.00")         # 208,000 - 401(k) 13,000
    assert D(m["box3_ss_wages"]) == D("184500.00")
    assert D(m["box4_ss_withheld"]) == D("11439.00")
    assert D(m["box5_medicare_wages"]) == D("208000.00")
    assert D(m["box6_medicare_withheld"]) == D("3088.00")   # 3,016 + 72 Additional Medicare
    assert m["box12"] == [{"code": "D", "amount": "13000.00"}]
    assert m["ssn"] == "XXX-XX-6789"

    w3 = api.get(f"/clients/{cid}/forms/w3/2026", headers=h).json()
    assert w3["box_c_total_w2s"] == 2
    assert D(w3["box1_wages"]) == sum(D(w["box1_wages"]) for w in w2.values())


def test_941_quarters_add_up_to_w2(api, world):
    h, cid = world["h"], world["tx"]["id"]
    quarters = [api.get(f"/clients/{cid}/forms/941/2026/{q}", headers=h).json() for q in (1, 2, 3, 4)]
    w3 = api.get(f"/clients/{cid}/forms/w3/2026", headers=h).json()
    assert sum(D(q["line2_wages"]) for q in quarters) == D(w3["box1_wages"])
    assert sum(D(q["line3_federal_withheld"]) for q in quarters) == D(w3["box2_federal_withheld"])
    q1 = quarters[0]
    assert q1["line1_employees"] == 2
    assert D(q1["line5a_tax"]) == (D(q1["line5a_ss_wages"]) * D("0.124")).quantize(D("0.01"))
    assert abs(D(q1["line7_fractions_of_cents"])) < D("1.00")
    assert sum(D(v) for v in q1["line16_monthly_liability"].values()) == D(q1["line10_total_after_adjustments"])


def test_state_quarterly_report(api, world):
    h, cid = world["h"], world["tx"]["id"]
    q1 = api.get(f"/clients/{cid}/forms/state/TX/2026/1", headers=h).json()
    # Both employees pass the $9,000 TX base in Q1: 9,000 each taxable
    assert D(q1["totals"]["TX_SUI"]["taxable_wages"]) == D("18000.00")
    # 18,000 x 1.5% = 270.00, but each paycheck rounds to the cent: Sam's 1,935 x 1.5% = 29.025 -> 29.03
    assert D(q1["totals"]["TX_SUI"]["employer"]) == D("270.02")
    q2 = api.get(f"/clients/{cid}/forms/state/TX/2026/2", headers=h).json()
    assert D(q2["totals"]["TX_SUI"]["taxable_wages"]) == D("0.00")


def test_ledger_balances_and_matches_payroll(api, world):
    h, cid = world["h"], world["tx"]["id"]
    tb = api.get(f"/clients/{cid}/reports/trial-balance", params={"as_of": "2026-12-31"}, headers=h).json()
    assert D(tb["total_debit"]) == D(tb["total_credit"])
    rows = {r["number"]: r for r in tb["rows"]}
    gross = sum(D(s["gross"]) for r in world["runs"] for s in r["stubs"])
    assert D(rows["6000"]["debit"]) == gross
    w3 = api.get(f"/clients/{cid}/forms/w3/2026", headers=h).json()
    assert D(rows["2200"]["credit"]) == D(w3["box2_federal_withheld"])

    pl = api.get(f"/clients/{cid}/reports/income-statement", params={"start": "2026-01-01", "end": "2026-12-31"}, headers=h).json()
    assert D(pl["net_income"]) < 0
    bs = api.get(f"/clients/{cid}/reports/balance-sheet", params={"as_of": "2026-12-31"}, headers=h).json()
    assert D(bs["assets"]) == D(bs["liabilities"]) + D(bs["equity"])


def test_manual_entry_and_bank_import(api, world):
    h, cid = world["h"], world["tx"]["id"]
    bad = api.post(f"/clients/{cid}/journal-entries", headers=h, json={
        "entry_date": "2026-01-02", "memo": "unbalanced",
        "lines": [{"account": "1000", "debit": "100"}, {"account": "3000", "credit": "90"}]})
    assert bad.status_code == 422
    ok = api.post(f"/clients/{cid}/journal-entries", headers=h, json={
        "entry_date": "2026-01-02", "memo": "Owner contribution",
        "lines": [{"account": "1000", "debit": "50000"}, {"account": "3000", "credit": "50000"}]})
    assert ok.status_code == 201
    csv_text = "date,description,amount\n2026-01-05,Square deposit,1250.00\n2026-01-06,Sysco,-420.15\n"
    hdr = {**h, "Content-Type": "text/csv"}
    assert api.post(f"/clients/{cid}/bank-import", headers=hdr, content=csv_text).json() == {"imported": 2}
    assert api.post(f"/clients/{cid}/bank-import", headers=hdr, content=csv_text).json() == {"imported": 0}


def test_deadlines_and_reminders(api, world):
    h, cid = world["h"], world["tx"]["id"]
    gen = api.post(f"/clients/{cid}/deadlines/generate/2026", headers=h).json()
    kinds = {(d["kind"], d["period_label"]): d["due_date"] for d in gen}
    assert kinds[("941", "2026-Q3")] == "2026-11-02"
    assert kinds[("TX_SUI", "2026-Q1")] == "2026-04-30"

    window = api.get("/deadlines", params={"start": "2027-01-25", "end": "2027-02-01"}, headers=h).json()
    assert {"941", "940", "W-2"} <= {d["kind"] for d in window}
    # Semiweekly deposits were created when each run was approved
    deposits = api.get("/deadlines", params={"start": "2026-01-01", "end": "2026-12-31", "client_id": cid}, headers=h).json()
    assert sum(d["kind"] == "FED_DEPOSIT" for d in deposits) == 26

    r = api.post("/admin/run-reminders", params={"today": "2027-01-25"}, headers=h).json()
    assert r["sent"] >= 3 and "due in 7 days" in r["outbox"][0]["subject"]
    again = api.post("/admin/run-reminders", params={"today": "2027-01-25"}, headers=h).json()
    assert again["sent"] == 0


def test_tenant_isolation(api, world):
    other = api.post("/firms", json={"firm_name": "Other CPA", "admin_email": "x@other.test", "admin_name": "X"}).json()
    oh = auth(other["api_token"])
    cid = world["tx"]["id"]
    assert api.get("/clients", headers=oh).json() == []
    assert api.get(f"/clients/{cid}/forms/w2/2026", headers=oh).status_code == 404
    assert api.get(f"/pay-runs/{world['runs'][0]['id']}", headers=oh).status_code == 404
    assert api.post(f"/employees/{world['high']['id']}/w4", headers=oh,
                    json={"effective_from": "2026-01-01", "w4": {}}).status_code == 404
    assert api.get("/clients").status_code == 401


def test_client_contact_sees_only_their_company(api, world):
    h = world["h"]
    wa = api.post("/clients", headers=h, json={"legal_name": "Rainier Bikes Inc", "ein": "91-1111111", "home_state": "WA",
                                               "state_accounts": [{"state": "WA", "employee_count": 8}]}).json()
    contact = api.post("/users", headers=h, json={"email": "owner@cafe.test", "name": "Cafe Owner",
                                                  "role": "client_contact", "client_id": world["tx"]["id"]}).json()
    ch = auth(contact["api_token"])
    assert [c["id"] for c in api.get("/clients", headers=ch).json()] == [world["tx"]["id"]]
    assert api.get(f"/clients/{wa['id']}/employees", headers=ch).status_code == 404
    assert api.post("/clients", headers=ch, json={"legal_name": "x", "ein": "1", "home_state": "TX"}).status_code == 403


def test_washington_client_payroll(api, world):
    h = world["h"]
    wa = next(c for c in api.get("/clients", headers=h).json() if c["home_state"] == "WA")
    emp = api.post(f"/clients/{wa['id']}/employees", headers=h, json={
        "first_name": "Ana", "last_name": "Kim", "ssn": "111-22-3333", "work_state": "WA", "pay_type": "salary",
        "pay_rate": "3000", "pay_frequency": "biweekly", "hire_date": "2026-01-01", "w4": {"filing_status": "single"},
    }).json()
    run = api.post(f"/clients/{wa['id']}/pay-runs", headers=h, json={
        "period_start": "2026-05-18", "period_end": "2026-05-31", "pay_date": "2026-06-05"}).json()
    stub = stub_for(run, emp["id"])
    assert line(stub, "WA_PFML") == D("24.21")
    assert line(stub, "WA_PFML", "employer") is None       # 8 employees: small employer
    assert line(stub, "WA_CARES") == D("17.40")
    assert any("WA_LNI" in w for w in stub["warnings"])


def test_unsupported_state_is_rejected(api, world):
    r = api.post(f"/clients/{world['tx']['id']}/employees", headers=world["h"], json={
        "first_name": "C", "last_name": "A", "ssn": "1", "work_state": "CA", "pay_type": "salary",
        "pay_rate": "1", "pay_frequency": "monthly", "hire_date": "2026-01-01"})
    assert r.status_code == 422 and "CA" in r.json()["detail"]


def test_tax_rules_endpoint(api, world):
    rules = api.get("/tax-rules", params={"on": "2027-01-01", "jurisdiction": "WA"}, headers=world["h"]).json()
    pfml = next(r for r in rules if r["ref"].startswith("WA/WA_PFML"))
    assert pfml["ref"] == "WA/WA_PFML@2027-01-01" and pfml["citations"]


def test_nevada_modified_business_tax(api, world):
    h = world["h"]
    nv = api.post("/clients", headers=h, json={"legal_name": "Silver State Plumbing", "ein": "88-0000001",
                                               "home_state": "NV"}).json()
    for i in range(3):
        api.post(f"/clients/{nv['id']}/employees", headers=h, json={
            "first_name": f"P{i}", "last_name": "Worker", "ssn": f"222-33-44{i}0", "work_state": "NV",
            "pay_type": "salary", "pay_rate": "10000", "pay_frequency": "monthly", "hire_date": "2026-01-01"})
    for month in (1, 2, 3):
        end = dt.date(2026, month + 1, 1) - dt.timedelta(days=1)
        run = api.post(f"/clients/{nv['id']}/pay-runs", headers=h, json={
            "period_start": f"2026-{month:02d}-01", "period_end": end.isoformat(), "pay_date": end.isoformat()}).json()
        api.post(f"/pay-runs/{run['id']}/approve", headers=h)
    # Q1 wages 90,000 - health benefits 4,000 - 50,000 exemption = 36,000 x 1.17% = 421.20
    r = api.get(f"/clients/{nv['id']}/forms/nv-mbt/2026/1", params={"health_benefits": "4000"}, headers=h).json()
    assert r["gross_wages"] == "90000.00" and r["taxable_wages"] == "36000.00" and r["tax_due"] == "421.20"
