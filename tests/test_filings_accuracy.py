"""Are the numbers on the tax page right?

A full year of payroll for a small Texas business, entered through the web
UI like an owner would. Every expected figure below is computed by hand in
this file from the pay inputs (hours, rates, deductions) and the published
2026 rates, not read back from the engine, and then every form is checked
against those figures and against each other:

    deposits = 941s = W-2/W-3,  940 = FUTA lines,  state report = SUI lines,
    1099-NEC / 945 = contractor payments,  Schedule C = books.
"""

import csv
import datetime as dt
import io
import re
import zipfile
from decimal import ROUND_HALF_UP, Decimal

import pytest
from fastapi.testclient import TestClient

from cpa_tax.api.app import app
from cpa_tax.db import session as dbs
from cpa_tax.db.models import Client, Deadline, PayStub

D = Decimal


def c(x) -> Decimal:
    return D(x).quantize(D("0.01"), ROUND_HALF_UP)


PAYDAYS = [dt.date(2026, 1, 9) + dt.timedelta(days=14 * i) for i in range(26)]   # Jan 9 ... Dec 25
C_START = dt.date(2026, 7, 10)

# Hand-computed pay per check
A_GROSS = D("25") * 80                          # hourly $25 x 80h = 2,000
B_GROSS = D("78000") / 26                       # salary $78,000/yr biweekly = 3,000
B_401K, B_S125 = D("200"), D("100")             # 401k reduces FIT wages only; section 125 reduces FIT, FICA, FUTA, SUI
C_GROSS = D("20") * 40                          # part-time $20 x 40h = 800, from July 10
C_CHECKS = sum(1 for p in PAYDAYS if p >= C_START)

GROSS = {"A": A_GROSS * 26, "B": B_GROSS * 26, "C": C_GROSS * C_CHECKS}
FICA_WAGES = {"A": GROSS["A"], "B": (B_GROSS - B_S125) * 26, "C": GROSS["C"]}
FIT_WAGES = {"A": GROSS["A"], "B": (B_GROSS - B_S125 - B_401K) * 26, "C": GROSS["C"]}
SS_PER_CHECK = {"A": c(A_GROSS * D("0.062")), "B": c((B_GROSS - B_S125) * D("0.062")), "C": c(C_GROSS * D("0.062"))}
MED_PER_CHECK = {"A": c(A_GROSS * D("0.0145")), "B": c((B_GROSS - B_S125) * D("0.0145")), "C": c(C_GROSS * D("0.0145"))}
CHECKS = {"A": 26, "B": 26, "C": C_CHECKS}
SUI_RATE = D("0.027")


@pytest.fixture(scope="module")
def web():
    with TestClient(app) as w:
        r = w.post("/app/signup", data={"business_name": "Accurate Roofing LLC", "owner_name": "Ana", "email": "ana@accurate.test",
                                        "password": "long-enough-pw", "state": "TX", "entity_type": "single_member_llc",
                                        "ein": "74-1112223", "deposit_schedule": "monthly"})
        assert r.status_code == 200
        w.cookies.set("cpa_today", "2027-01-05")
        w.post("/app/settings", data={"legal_name": "Accurate Roofing LLC", "entity_type": "single_member_llc",
                                      "deposit_schedule": "monthly", "sui_rate_TX": "2.7", "sui_acct_TX": "12-345678-9",
                                      "count_TX": "3"})
        ids = {}

        def add(key, **kw):
            base = {"work_state": "TX", "pay_frequency": "biweekly", "employment_type": "full_time", "filing_status": "single"}
            r = w.post("/app/employees/new", data={**base, **kw})
            assert "Added" in r.text, r.text[:400]
            ids[key] = int(re.search(r"/app/employees/(\d+)", str(r.url)).group(1))

        add("A", first_name="Alex", last_name="Hourly", ssn="111-22-3333", pay_type="hourly", pay_rate="25", hire_date="2025-03-01")
        add("B", first_name="Bea", last_name="Salary", ssn="222-33-4444", pay_type="salary", pay_rate="78000",
            hire_date="2024-05-01", filing_status="mfj")
        for pay in PAYDAYS:
            if pay == C_START:
                add("C", first_name="Cal", last_name="Parttime", ssn="333-44-5555", pay_type="hourly", pay_rate="20",
                    hire_date="2026-07-01", employment_type="part_time")
            end = pay - dt.timedelta(days=5)
            data = {"period_start": str(end - dt.timedelta(days=13)), "period_end": str(end), "pay_date": str(pay),
                    f"e{ids['A']}_hours": "80", f"e{ids['B']}_k401": "200", f"e{ids['B']}_health": "100"}
            if "C" in ids:
                data[f"e{ids['C']}_hours"] = "40"
            r = w.post("/app/payroll", data=data)
            run = int(re.search(r"/app/payroll/(\d+)", str(r.url)).group(1))
            assert "Payroll approved" in w.post(f"/app/payroll/{run}/approve").text

        # contractors: one with W-9 over $2,000, one without W-9 (24% backup), a corporation, card payments
        def contractor(**kw):
            r = w.post("/app/contractors", data=kw)
            return int(re.search(r"/app/contractors/(\d+)", str(r.url)).group(1))

        torres = contractor(name="Mike Torres", entity_type="sole_prop", tin="456-78-9012", w9_received_on="2026-01-02")
        smith = contractor(name="Dave Smith", entity_type="individual")
        supply = contractor(name="ABC Supply Inc.", entity_type="corporation", tin="12-3456789", w9_received_on="2026-01-02")
        for cid, day, amt, method in [(torres, "2026-03-01", "1800", "check"), (torres, "2026-08-01", "2400", "ach"),
                                      (torres, "2026-09-01", "5000", "card"), (smith, "2026-05-01", "1500", "check"),
                                      (supply, "2026-06-01", "9000", "check")]:
            w.post(f"/app/contractors/{cid}/payments", data={"paid_on": day, "amount": amt, "method": method})
        csv_text = "date,description,amount\n2026-02-01,CUSTOMER PAYMENT,250000.00\n2026-04-01,HOME DEPOT,-12000.00\n"
        w.post("/app/books/import", files={"file": ("b.csv", csv_text, "text/csv")})
        page = w.get("/app/books").text
        for entry, guess in zip(re.findall(r"categorize/(\d+)", page), re.findall(r'<option value="(\d+)" selected>', page),
                                strict=True):
            w.post(f"/app/books/categorize/{entry}", data={"account": guess})
        w.get("/app/taxes?year=2026")      # generates the year's deadlines
        yield w, ids


def _client_and_deadlines():
    with dbs.SessionLocal() as s:
        client = s.query(Client).filter(Client.legal_name == "Accurate Roofing LLC").one()
        dls = {(d.kind, d.period_label): d.id for d in s.query(Deadline).filter(Deadline.client_id == client.id)}
        return client.id, dls


def _summary(w, deadline_id) -> dict[str, Decimal | str]:
    """Read a filing back from its CSV download (the same file the owner gets)."""
    r = w.get(f"/app/deadlines/{deadline_id}/download?fmt=csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    out = {}
    for row in rows[4:]:
        if len(row) == 2 and row[0]:
            try:
                out[row[0]] = D(row[1])
            except ArithmeticError:
                out[row[0]] = row[1]
        elif not row:
            break
    return out


def test_w2_w3_match_hand_computation(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    s = _summary(w, dls[("W-2", "2026")])
    assert s["W-3 box c Total number of Forms W-2"] == 3
    assert s["Box 1 Wages, tips, other compensation"] == sum(FIT_WAGES.values())
    assert s["Box 3 Social security wages"] == sum(FICA_WAGES.values())
    assert s["Box 5 Medicare wages and tips"] == sum(FICA_WAGES.values())
    assert s["Box 4 Social security tax withheld"] == sum(SS_PER_CHECK[k] * CHECKS[k] for k in CHECKS)
    assert s["Box 6 Medicare tax withheld"] == sum(MED_PER_CHECK[k] * CHECKS[k] for k in CHECKS)
    assert s["Box 12a Deferred compensation"] == B_401K * 26


def test_941s_add_up_to_the_w3_and_to_the_deposits(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    w3 = _summary(w, dls[("W-2", "2026")])
    q = [_summary(w, dls[("941", f"2026-Q{i}")]) for i in (1, 2, 3, 4)]
    total = lambda key: sum(x[key] for x in q)  # noqa: E731
    assert total("Line 2 Wages, tips, and other compensation") == w3["Box 1 Wages, tips, other compensation"]
    assert total("Line 3 Federal income tax withheld") == w3["Box 2 Federal income tax withheld"]
    assert total("Line 5a col 1 Taxable social security wages") == w3["Box 3 Social security wages"]
    assert total("Line 5c col 1 Taxable Medicare wages") == w3["Box 5 Medicare wages and tips"]
    for x in q:
        assert x["Line 5a col 2"] == c(x["Line 5a col 1 Taxable social security wages"] * D("0.124"))
        assert x["Line 5c col 2"] == c(x["Line 5c col 1 Taxable Medicare wages"] * D("0.029"))
        assert abs(x["Line 7 Current quarter's adjustment for fractions of cents"]) < D("0.10")
    # Line 12 = what was actually withheld and owed: FIT + both halves of SS and Medicare
    line12 = total("Line 12 Total taxes after adjustments and nonrefundable credits")
    assert line12 == (w3["Box 2 Federal income tax withheld"] + 2 * w3["Box 4 Social security tax withheld"]
                      + 2 * w3["Box 6 Medicare tax withheld"])
    # ... and every dollar of it is in exactly one monthly deposit
    deposits = [_summary(w, i) for (k, _), i in dls.items() if k == "FED_DEPOSIT"]
    assert len(deposits) == 12
    assert sum(d["Deposit due"] for d in deposits) == line12
    # 941 line 1: employees paid in the period including the 12th. Q1/Q2: A and B. Q3/Q4: A, B and C.
    assert [x["Line 1 Number of employees"] for x in q] == [2, 2, 3, 3]


def test_marking_deposits_done_fills_941_line_13(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    before = _summary(w, dls[("941", "2026-Q1")])
    assert before["Line 13 Total deposits for this quarter"] == 0
    for m in ("01", "02", "03"):
        w.post(f"/app/deadlines/{dls[('FED_DEPOSIT', f'2026-{m}')]}/done")
    after = _summary(w, dls[("941", "2026-Q1")])
    assert after["Line 13 Total deposits for this quarter"] == before[
        "Line 12 Total taxes after adjustments and nonrefundable credits"]
    assert after["Line 14 Balance due"] == 0


def test_940_matches_hand_computation(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    s = _summary(w, dls[("940", "2026")])
    assert s["Line 1a State"] == "TX"
    assert s["Line 3 Total payments to all employees"] == sum(GROSS.values())
    assert s["Line 4 Payments exempt from FUTA tax"] == B_S125 * 26
    assert s["Line 7 Total taxable FUTA wages"] == 3 * 7000              # everyone passed the $7,000 base
    assert s["Line 5 Total of payments made to each employee in excess of $7,000"] == sum(FICA_WAGES.values()) - 21000
    assert s["Line 8 FUTA tax before adjustments"] == D("126.00")        # 21,000 x 0.6%
    assert s["Line 12 Total FUTA tax after adjustments"] == D("126.00")
    # Form 940 requires line 17 (sum of quarterly liabilities) to equal line 12 exactly
    r = w.get(f"/app/deadlines/{dls[('940', '2026')]}/download?fmt=csv").content.decode("utf-8-sig")
    assert D(re.search(r"Line 17 Total,([\d.]+)", r).group(1)) == D("126.00")
    # A and B reach $7,000 in Q1/Q2 (2,000 and 2,900 a check); C (800 a check from July) in Q4
    q = {m.group(1): D(m.group(2)) for m in re.finditer(r"^Q(\d),([\d.]+)", r, re.M)}
    assert q["1"] + q["2"] == D("84.00") and q["3"] + q["4"] == D("42.00")


def test_texas_sui_matches_hand_computation(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    q = [_summary(w, dls[("TX_SUI", f"2026-Q{i}")]) for i in (1, 2, 3, 4)]
    # $9,000 per employee per year at 2.7%. A and B hit the base in Q2; C in Q4.
    assert sum(x["Taxable wages"] for x in q) == 3 * 9000
    assert sum(x["Total due"] for x in q) == c(3 * 9000 * SUI_RATE)
    assert sum(x["Total gross wages this quarter"] for x in q) == sum(GROSS.values())
    assert q[0]["State account number"] == "12-345678-9"


def test_1099_nec_and_945(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    s = _summary(w, dls[("1099-NEC", "2026")])
    # Torres: 1,800 + 2,400 by check/ACH = 4,200 (the 5,000 by card is the card company's 1099-K).
    # Smith: 1,500, under $2,000 but 24% was withheld (no W-9), so a 1099-NEC is required anyway.
    # ABC Supply Inc.: a corporation, no 1099-NEC.
    assert s["Number of Forms 1099-NEC"] == 2
    assert s["Total box 1 Nonemployee compensation"] == D("5700.00")
    assert s["Total box 4 Federal income tax withheld"] == D("360.00")
    assert _summary(w, dls[("945", "2026")])["Line 3 Total taxes"] == D("360.00")


def test_schedule_c_matches_books(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    s = _summary(w, dls[("1040", "2026")])
    assert s["Total income"] == D("250000.00")
    employer_taxes = (sum(SS_PER_CHECK[k] * CHECKS[k] for k in CHECKS) + sum(MED_PER_CHECK[k] * CHECKS[k] for k in CHECKS)
                      + D("126.00") + c(3 * 9000 * SUI_RATE))
    contract_labor = D("1800") + D("2400") + D("5000") + D("1500") + D("9000")
    expenses = sum(GROSS.values()) + employer_taxes + contract_labor + D("12000")
    # FUTA per check can differ from 126.00 by cents (see 940 test)
    assert abs(s["Total expenses"] - expenses) <= D("0.05")
    assert s["Net profit"] == s["Total income"] - s["Total expenses"]


def test_every_item_on_the_page_downloads(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    for kind, label in [("FED_DEPOSIT", "2026-05"), ("941", "2026-Q2"), ("940", "2026"), ("1040-ES", "2026-2"),
                        ("NEW_HIRE", None)]:
        did = next(i for (k, lab), i in dls.items() if k == kind and (label is None or lab == label))
        page = w.get(f"/app/deadlines/{did}")
        assert page.status_code == 200, (kind, page.text[:300])
        pdf = w.get(f"/app/deadlines/{did}/download?fmt=pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
        from pypdf import PdfReader
        text = "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(pdf.content)).pages)
        assert "?" not in text, (kind, text)   # no unprintable (Chinese) characters
    page = w.get(f"/app/deadlines/{dls[('FED_DEPOSIT', '2026-05')]}").text
    assert "IRS Direct Pay" in page and "EFTPS" in page and "Business Tax Account" in page
    z = zipfile.ZipFile(io.BytesIO(w.get("/app/taxes/2026/all.zip").content))
    names = z.namelist()
    assert "00_index.csv" in names and sum(n.endswith(".pdf") for n in names) == sum(n.endswith(".csv") for n in names) - 1
    assert any("_941_" in n for n in names) and any("_940_" in n for n in names)
    from pypdf import PdfReader
    for n in names:
        if n.endswith(".pdf"):
            text = "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(z.read(n))).pages)
            assert "?" not in text, (n, text)


def test_zero_hour_employees_get_no_stub(web):
    with dbs.SessionLocal() as s:
        assert s.query(PayStub).filter(PayStub.gross == 0).count() == 0


def test_federal_withholding_matches_pub_15t_by_hand(web):
    """Worksheet 1A, 2026 annual tables, single, standard withholding:
    Alex: $2,000 x 26 = $52,000 - $8,600 = $43,400 -> $1,240 + 12% x ($43,400 - $19,900) = $4,060 / 26 = $156.15
    Cal:  $800 x 26 = $20,800 - $8,600 = $12,200 -> 10% x ($12,200 - $7,500) = $470 / 26 = $18.08"""
    w, _ = web
    _, dls = _client_and_deadlines()
    text = w.get(f"/app/deadlines/{dls[('W-2', '2026')]}/download?fmt=csv").content.decode("utf-8-sig")
    rows = {r[0]: r for r in csv.reader(io.StringIO(text)) if r and r[0] in ("Alex Hourly", "Cal Parttime")}
    assert D(rows["Alex Hourly"][3]) == D("156.15") * 26
    assert D(rows["Cal Parttime"][3]) == D("18.08") * C_CHECKS


def test_941_does_not_ask_twice_for_money_already_due_as_deposits(web):
    w, _ = web
    _, dls = _client_and_deadlines()
    page = w.get(f"/app/deadlines/{dls[('941', '2026-Q4')]}").text
    assert "pay them again with the 941" in page
    assert re.search(r"Amount to pay</div><div class=\"big\">([^<]+)", page).group(1) == "$0.00"
