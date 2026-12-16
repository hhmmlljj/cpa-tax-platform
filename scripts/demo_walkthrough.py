"""Walk the whole MVP loop against a running API server.

    uv run uvicorn cpa_tax.api.app:app --port 8000      # in one terminal
    uv run python scripts/demo_walkthrough.py            # in another

Creates a CPA firm, a Texas cafe and a Washington bike shop, hires three
employees, runs and approves Q1 2026 payroll, then prints a pay stub, the
trial balance, Form 941 for Q1, W-2 data and upcoming deadlines.
"""

from __future__ import annotations

import datetime as dt
import os
import sys

import httpx

BASE = os.environ.get("API_URL", "http://127.0.0.1:8000")


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=30)

    def call(method, path, **kw):
        r = c.request(method, path, **kw)
        if r.status_code >= 400:
            print(f"FAILED {method} {path}: {r.status_code} {r.text}")
            sys.exit(1)
        return r.json()

    stamp = dt.datetime.now().strftime("%H%M%S")
    firm = call("POST", "/firms", json={"firm_name": "Demo CPA Group", "admin_email": f"admin+{stamp}@demo.test", "admin_name": "Demo Admin"})
    c.headers["Authorization"] = f"Bearer {firm['api_token']}"
    print(f"1. Firm {firm['firm_id']} created")

    tx = call("POST", "/clients", json={"legal_name": "Lone Star Cafe LLC", "ein": "12-3456789", "home_state": "TX",
                                        "deposit_schedule": "monthly", "state_accounts": [{"state": "TX", "sui_rate": "0.015"}]})
    wa = call("POST", "/clients", json={"legal_name": "Rainier Bikes Inc", "ein": "91-1234567", "home_state": "WA",
                                        "deposit_schedule": "semiweekly",
                                        "state_accounts": [{"state": "WA", "sui_rate": "0.012", "employee_count": 60,
                                                            "lni_employer_hourly": "0.90", "lni_employee_hourly": "0.25"}]})
    print(f"2. Clients: {tx['legal_name']} (#{tx['id']}), {wa['legal_name']} (#{wa['id']})")

    maria = call("POST", f"/clients/{tx['id']}/employees", json={
        "first_name": "Maria", "last_name": "Lopez", "ssn": "123-45-6789", "work_state": "TX", "pay_type": "salary",
        "pay_rate": "4000", "pay_frequency": "biweekly", "hire_date": "2025-06-01", "w4": {"filing_status": "mfj", "dependents_credit": "2000"}})
    sam = call("POST", f"/clients/{tx['id']}/employees", json={
        "first_name": "Sam", "last_name": "Nguyen", "ssn": "987-65-4321", "work_state": "TX", "pay_type": "hourly",
        "pay_rate": "18.50", "pay_frequency": "biweekly", "hire_date": "2026-01-01", "w4": {"filing_status": "single"}})
    ana = call("POST", f"/clients/{wa['id']}/employees", json={
        "first_name": "Ana", "last_name": "Kim", "ssn": "111-22-3333", "work_state": "WA", "pay_type": "salary",
        "pay_rate": "3000", "pay_frequency": "biweekly", "hire_date": "2026-01-01", "w4": {"filing_status": "single"}})
    print(f"3. Employees: {maria['first_name']}, {sam['first_name']} (TX), {ana['first_name']} (WA)")

    payday = dt.date(2026, 1, 9)
    runs = 0
    first_wa = None
    while payday <= dt.date(2026, 3, 31):
        end = payday - dt.timedelta(days=5)
        period = {"period_start": (end - dt.timedelta(days=13)).isoformat(), "period_end": end.isoformat(), "pay_date": payday.isoformat()}
        r1 = call("POST", f"/clients/{tx['id']}/pay-runs", json={**period, "items": [
            {"employee_id": maria["id"], "deductions": [{"code": "401k", "amount": "200", "kind": "pretax_401k"}]},
            {"employee_id": sam["id"], "hours": "80", "overtime_hours": "6"}]})
        r2 = call("POST", f"/clients/{wa['id']}/pay-runs", json={**period, "items": [{"employee_id": ana["id"], "hours": "80"}]})
        call("POST", f"/pay-runs/{r1['id']}/approve")
        call("POST", f"/pay-runs/{r2['id']}/approve")
        runs += 2
        first_wa = first_wa or r2
        payday += dt.timedelta(days=14)
    print(f"4. Ran and approved {runs} pay runs for Q1 2026")

    stub = first_wa["stubs"][0]
    print(f"\n   Ana's first pay stub ({stub['pay_date']}): gross {stub['gross']}, net {stub['net_pay']}")
    for ln in stub["lines"]:
        if ln["kind"] == "tax":
            print(f"     {ln['code']:<14}{ln['payer']:<10}{ln['amount']:>10}   {ln['rule_ref']}")

    tb = call("GET", f"/clients/{tx['id']}/reports/trial-balance", params={"as_of": "2026-03-31"})
    print(f"\n5. Cafe trial balance at 2026-03-31 (debits {tb['total_debit']} = credits {tb['total_credit']})")
    for r in tb["rows"]:
        print(f"     {r['number']} {r['name']:<38}{r['debit']:>12}{r['credit']:>12}")

    f941 = call("GET", f"/clients/{tx['id']}/forms/941/2026/1")
    print("\n6. Cafe Form 941, Q1 2026")
    for k in ("line1_employees", "line2_wages", "line3_federal_withheld", "line5a_tax", "line5c_tax",
              "line5e_total", "line7_fractions_of_cents", "line10_total_after_adjustments"):
        print(f"     {k:<34}{f941[k]:>12}")

    w2 = call("GET", f"/clients/{tx['id']}/forms/w2/2026")
    print("\n7. Cafe W-2 data, 2026 year to date")
    for w in w2:
        print(f"     {w['employee_name']:<14} ssn {w['ssn']}  box1 {w['box1_wages']}  box2 {w['box2_federal_withheld']}  "
              f"box3 {w['box3_ss_wages']}  box12 {w['box12']}")

    for cl in (tx, wa):
        call("POST", f"/clients/{cl['id']}/deadlines/generate/2026")
    dl = call("GET", "/deadlines", params={"start": "2026-04-01", "end": "2026-05-15"})
    print("\n8. Firm-wide deadlines, 2026-04-01 to 2026-05-15")
    for d in dl:
        print(f"     {d['due_date']}  client #{d['client_id']}  {d['kind']:<12}{d['description']}")

    rem = call("POST", "/admin/run-reminders", params={"today": "2026-04-23"})
    print(f"\n9. Reminder run for 2026-04-23 sent {rem['sent']} emails, e.g. \"{rem['outbox'][0]['subject']}\"")
    print("\nWalkthrough complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
