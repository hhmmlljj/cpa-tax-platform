"""A small business using the platform by itself, through the API."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from cpa_tax.api.app import app

D = Decimal


@pytest.fixture(scope="module")
def api():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def biz(api):
    r = api.post("/signup/business", json={
        "business_name": "Garcia Plumbing LLC", "owner_name": "Luis Garcia", "email": "Luis@GarciaPlumbing.test",
        "password": "pipes-and-wrenches", "state": "TX", "entity_type": "single_member_llc", "ein": "74-1234567"})
    assert r.status_code == 201, r.text
    j = r.json()
    return {"cid": j["client_id"], "h": {"Authorization": f"Bearer {j['api_token']}"}}


def test_signup_rejects_unsupported_state_and_short_password(api):
    base = {"business_name": "X", "owner_name": "X", "email": "x@x.test", "password": "longenough", "state": "CA"}
    assert api.post("/signup/business", json=base).status_code == 422
    assert api.post("/signup/business", json={**base, "state": "TX", "password": "short"}).status_code == 422


def test_login_with_password(api, biz):
    r = api.post("/login", json={"email": "luis@garciaplumbing.test", "password": "pipes-and-wrenches"})
    assert r.status_code == 200 and r.json()["client_id"] == biz["cid"]
    assert api.post("/login", json={"email": "luis@garciaplumbing.test", "password": "nope"}).status_code == 401


def test_owner_sees_only_their_business(api, biz):
    clients = api.get("/clients", headers=biz["h"]).json()
    assert [c["id"] for c in clients] == [biz["cid"]] and clients[0]["entity_type"] == "single_member_llc"
    # A business can't create other clients the way a CPA firm can
    assert api.post("/clients", headers=biz["h"], json={"legal_name": "Other", "home_state": "TX"}).status_code == 403


def test_owner_can_invite_an_accountant_scoped_to_the_business(api, biz):
    r = api.post("/users", headers=biz["h"], json={"email": "cpa@books.test", "name": "Their CPA", "role": "accountant"})
    assert r.status_code == 201
    ah = {"Authorization": f"Bearer {r.json()['api_token']}"}
    assert [c["id"] for c in api.get("/clients", headers=ah).json()] == [biz["cid"]]
    assert api.post("/users", headers=biz["h"], json={"email": "x@y.test", "name": "X", "role": "cpa_admin"}).status_code == 403


def test_employee_profile_and_edit(api, biz):
    h, cid = biz["h"], biz["cid"]
    r = api.post(f"/clients/{cid}/employees", headers=h, json={
        "first_name": "Carlos", "last_name": "Mendoza", "ssn": "123-45-4821", "work_state": "TX", "pay_type": "hourly",
        "pay_rate": "28", "pay_frequency": "biweekly", "hire_date": "2026-03-02", "employment_type": "full_time",
        "job_title": "Plumber", "w4": {"filing_status": "mfj"}})
    assert r.status_code == 201, r.text
    emp = r.json()
    assert emp["employment_type"] == "full_time" and emp["job_title"] == "Plumber"
    bad = api.post(f"/clients/{cid}/employees", headers=h, json={
        "first_name": "A", "last_name": "B", "ssn": "123", "work_state": "TX", "pay_type": "hourly",
        "pay_rate": "20", "pay_frequency": "biweekly", "hire_date": "2026-03-02"})
    assert bad.status_code == 422 and "SSN" in bad.json()["detail"]
    upd = api.patch(f"/employees/{emp['id']}", headers=h, json={"pay_rate": "30", "employment_type": "seasonal"})
    assert upd.status_code == 200 and upd.json()["pay_rate"] == "30.00" and upd.json()["employment_type"] == "seasonal"
    assert api.patch(f"/employees/{emp['id']}", headers=h, json={"work_state": "CA"}).status_code == 422


def test_contractors_and_1099_nec(api, biz):
    h, cid = biz["h"], biz["cid"]

    def add(**kw):
        r = api.post(f"/clients/{cid}/contractors", headers=h, json=kw)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def pay(con_id, amount, method="check", when="2026-05-01"):
        r = api.post(f"/contractors/{con_id}/payments", headers=h, json={"paid_on": when, "amount": amount, "method": method})
        assert r.status_code == 201, r.text
        return r.json()

    rivera = add(name="Rivera Drywall", business_name="Rivera Drywall LLC", entity_type="llc", tin="82-7654321", tin_type="ein", w9_received_on="2026-01-10")
    small = add(name="Ana Lopez", tin="111-22-3333")
    corp = add(name="Lone Star Electric Inc.", entity_type="corporation", tin="75-1111111")
    no_w9 = add(name="Mike Chen")
    card = add(name="Card Paid Co", tin="222-33-4444")

    pay(rivera, "6000"), pay(rivera, "2450", "ach", "2026-09-01")
    pay(small, "1450")
    pay(corp, "12900")
    p = pay(no_w9, "1000", "cash")
    assert p["backup_withholding"] == "240.00"     # no taxpayer ID: 24%
    pay(card, "5000", "card")

    summary = {r["name"]: r for r in api.get(f"/clients/{cid}/contractors/summary/2026", headers=h).json()}
    assert summary["Rivera Drywall"]["needs_1099"] and summary["Rivera Drywall"]["reportable"] == "8450.00"
    assert not summary["Ana Lopez"]["needs_1099"]                       # under $2,000
    assert not summary["Lone Star Electric Inc."]["needs_1099"]         # corporation
    assert summary["Mike Chen"]["needs_1099"] and summary["Mike Chen"]["missing_w9"]   # backup withholding: any amount
    assert not summary["Card Paid Co"]["needs_1099"]                    # paid by card: reported on 1099-K

    forms = api.get(f"/clients/{cid}/forms/1099-nec/2026", headers=h).json()
    by = {f["recipient_name"]: f for f in forms["forms"]}
    assert set(by) == {"Rivera Drywall LLC", "Mike Chen"}
    assert by["Rivera Drywall LLC"]["box1_nonemployee_compensation"] == "8450.00"
    assert by["Rivera Drywall LLC"]["recipient_tin"] == "**-***4321"
    assert by["Mike Chen"]["box4_federal_withheld"] == "240.00" and by["Mike Chen"]["missing_tin"]
    assert forms["form_945_backup_withholding"] == "240.00"

    # Payments went to the ledger: contract labor expense and the 24% held back
    tb = {r["number"]: r for r in api.get(f"/clients/{cid}/reports/trial-balance", params={"as_of": "2026-12-31"}, headers=h).json()["rows"]}
    assert D(tb["6200"]["debit"]) == D("28800.00")
    assert D(tb["2260"]["credit"]) == D("240.00")

    # W-9 arrives later: no more backup withholding
    assert api.post(f"/contractors/{no_w9}/w9", headers=h, json={"tin": "333-44-5555", "received_on": "2026-06-01"}).status_code == 200
    assert pay(no_w9, "500", when="2026-06-02")["backup_withholding"] == "0.00"


def test_owner_tax_overview(api, biz):
    h, cid = biz["h"], biz["cid"]
    # Revenue so far this year
    api.post(f"/clients/{cid}/journal-entries", headers=h, json={"entry_date": "2026-06-30", "memo": "Jobs H1",
             "lines": [{"account": "1000", "debit": "150000"}, {"account": "4000", "credit": "150000"}]})
    r = api.put(f"/clients/{cid}/owner-tax", headers=h, json={"filing_status": "mfj", "prior_year_tax": "18200",
                "prior_year_agi": "120000", "payments": {"2026": ["4550", "4550", "4550"]}})
    assert r.status_code == 200, r.text
    o = api.get(f"/clients/{cid}/owner-tax/2026", params={"as_of": "2026-12-31"}, headers=h).json()
    assert o["se_tax_applies"]
    profit = D(o["profit_to_date"])
    assert profit == D("150000") - D("29300.00")    # contractor payments above, incl. the 500 after the W-9
    assert D(o["self_employment_tax"]["net_earnings"]) == (profit * D("0.9235")).quantize(D("0.01"))
    plan = o["estimated_tax_plan"]
    assert plan["required_annual"] == "18200.00"
    assert [i["paid"] for i in plan["installments"]] == ["4550.00", "4550.00", "4550.00", "0.00"]
    assert plan["installments"][3]["due"] == "2027-01-15"


def test_deadlines_and_todo_in_plain_language(api, biz):
    h, cid = biz["h"], biz["cid"]
    kinds = {(d["kind"], d["period_label"]) for d in api.post(f"/clients/{cid}/deadlines/generate/2026", headers=h).json()}
    assert {("1040", "2026"), ("1040-ES", "2026-4"), ("1099-NEC", "2026"), ("945", "2026"), ("941", "2026-Q4")} <= kinds
    t = api.get(f"/clients/{cid}/todo", params={"today": "2027-01-05"}, headers=h).json()
    titles = [u["title"] for u in t["upcoming"]]
    assert "Pay your estimated tax (installment 4)" in titles
    assert any("1099-NEC" in x for x in titles)
    assert any(m["key"] == "sui_rate_TX" for m in t["missing"])
