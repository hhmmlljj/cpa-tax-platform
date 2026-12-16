"""The business-facing web UI, driven like a browser: forms in, pages out."""

import re

import pytest
from fastapi.testclient import TestClient

from cpa_tax.api.app import app

TODAY = "2026-03-20"


def _signup(c: TestClient, email: str, name: str, state: str = "TX") -> None:
    r = c.post("/app/signup", data={
        "business_name": name, "owner_name": "Owner", "email": email, "password": "correct-horse",
        "state": state, "entity_type": "single_member_llc", "ein": "", "deposit_schedule": "monthly"})
    assert r.status_code == 200 and "signed up" in r.text, r.text[:500]
    c.cookies.set("cpa_today", TODAY)


@pytest.fixture(scope="module")
def web():
    with TestClient(app) as c:
        _signup(c, "owner@roofing.test", "Lone Star Roofing LLC")
        yield c


def _id(url: str) -> int:
    return int(re.search(r"/(\d+)(?:\?|$)", url).group(1))


def test_login_required_redirects(web):
    with TestClient(app) as anon:
        r = anon.get("/app/employees", follow_redirects=False)
        assert r.status_code in (302, 303, 307) and r.headers["location"].endswith("/app/login")


def test_full_flow_employee_payroll_w2(web):
    home = web.get("/app")
    assert home.status_code == 200 and "Lone Star Roofing" in home.text
    r = web.post("/app/employees/new", data={
        "first_name": "Ana", "last_name": "Lopez", "ssn": "123-45-6789", "work_state": "TX", "pay_type": "hourly",
        "pay_rate": "25", "pay_frequency": "biweekly", "hire_date": "2026-01-05", "employment_type": "full_time",
        "job_title": "Roofer", "filing_status": "single", "form_version": "2020"})
    assert r.status_code == 200 and "Added Ana Lopez" in r.text
    emp_id = _id(str(r.url))
    assert "123-45-6789" not in r.text and "6789" in r.text
    assert "EIN" in web.get("/app").text   # now that there is an employee, the missing EIN is flagged

    page = web.get("/app/payroll")
    assert f'name="e{emp_id}_hours"' in page.text
    r = web.post("/app/payroll", data={"period_start": "2026-03-01", "period_end": "2026-03-14",
                                       "pay_date": "2026-03-20", f"e{emp_id}_hours": "80", f"e{emp_id}_ot": "4"})
    assert r.status_code == 200 and "Approve payroll" in r.text, r.text[:800]
    run_id = _id(str(r.url))
    assert "$2,150.00" in r.text   # 80 x 25 + 4 x 37.50
    r = web.post(f"/app/payroll/{run_id}/approve")
    assert "Payroll approved" in r.text
    stub_id = int(re.search(r"/app/stubs/(\d+)", r.text).group(1))
    stub = web.get(f"/app/stubs/{stub_id}")
    assert stub.status_code == 200 and "Net pay" in stub.text and "Social Security" in stub.text

    w2 = web.get("/app/forms/w2/2026")
    assert w2.status_code == 200 and "$2,150.00" in w2.text and "XXX-XX-6789" in w2.text
    f941 = web.get("/app/forms/941/2026/1")
    assert f941.status_code == 200 and "$2,150.00" in f941.text
    st = web.get("/app/forms/state/2026/1")
    assert st.status_code == 200 and "Texas" in st.text


def test_contractor_without_w9_gets_backup_withholding(web):
    r = web.post("/app/contractors", data={"name": "Mike Drywall", "entity_type": "individual"})
    assert "Added Mike Drywall" in r.text
    cid = _id(str(r.url))
    r = web.post(f"/app/contractors/{cid}/payments", data={"paid_on": "2026-03-10", "amount": "1000", "method": "check"})
    assert "$240.00" in r.text
    r = web.post(f"/app/contractors/{cid}/w9", data={"tin": "987-65-4321", "tin_type": "ssn", "received_on": "2026-03-11"})
    assert "W-9 saved" in r.text
    assert web.get("/app/contractors").status_code == 200
    f = web.get("/app/forms/1099-nec/2026")
    assert f.status_code == 200 and "Mike Drywall" in f.text and "945" in f.text


def test_taxes_books_settings_pages(web):
    r = web.post("/app/taxes/owner", data={"year": "2026", "filing_status": "mfj", "prior_year_tax": "12000",
                                           "prior_year_agi": "90000", "ownership_pct": "100", "paid1": "3000"})
    assert "Saved." in r.text and "1040-ES" in r.text and "$3,000.00" in r.text
    csv = "date,description,amount\n2026-03-02,CUSTOMER PAYMENT JOB 14,8500.00\n2026-03-03,HOME DEPOT #1234,-412.66\n"
    r = web.post("/app/books/import", files={"file": ("bank.csv", csv, "text/csv")})
    assert "Imported 2 transactions" in r.text and "To categorize" in r.text
    entry = int(re.search(r"/app/books/categorize/(\d+)", r.text).group(1))
    r = web.post(f"/app/books/categorize/{entry}", data={"account": "4000"})
    assert "Categorized" in r.text
    r = web.post("/app/settings", data={"legal_name": "Lone Star Roofing LLC", "ein": "74-7654321",
                                        "entity_type": "single_member_llc", "deposit_schedule": "monthly",
                                        "sui_rate_TX": "2.7", "sui_acct_TX": "99-123456-7", "count_TX": "1"})
    assert "Company details saved" in r.text and 'value="2.7"' in r.text
    r = web.post("/app/settings/invite", data={"name": "Pat CPA", "email": "pat@cpa.test", "role": "accountant"})
    assert "temporary password" in r.text and "pat@cpa.test" in r.text
    for path in ("/app", "/app/employees", "/app/taxes", "/app/books"):
        assert web.get(path).status_code == 200, path


def test_other_business_cannot_see_this_one(web):
    emp = web.get("/app/employees")
    emp_id = int(re.search(r"/app/employees/(\d+)", emp.text).group(1))
    with TestClient(app) as other:
        _signup(other, "owner@pools.test", "Sunshine Pools", state="FL")
        assert "Ana" not in other.get("/app/employees").text
        assert other.get(f"/app/employees/{emp_id}").status_code in (403, 404)
        assert other.get(f"/app/ssn/{emp_id}").status_code in (403, 404)


def test_salary_is_entered_per_year(web):
    r = web.post("/app/employees/new", data={
        "first_name": "Maria", "last_name": "Nguyen", "ssn": "234-56-7712", "work_state": "TX", "pay_type": "salary",
        "pay_rate": "52000", "pay_frequency": "biweekly", "hire_date": "2026-01-05", "filing_status": "single"})
    assert "$52,000.00" in r.text and "$2,000.00" in r.text   # yearly shown, $2,000 per biweekly check
