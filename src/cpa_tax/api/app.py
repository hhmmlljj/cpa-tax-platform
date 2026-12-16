"""REST API. Authentication is a per-user bearer token for the MVP; swap in
SSO/OIDC before production. All tenancy checks live in the service layer."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Iterator
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from cpa_tax import contractors as con
from cpa_tax import services as svc
from cpa_tax.api import schemas as s
from cpa_tax.db import session as dbs
from cpa_tax.db.models import User
from cpa_tax.deadlines.reminders import OutboxNotifier, send_due_reminders
from cpa_tax.forms import service as forms
from cpa_tax.ledger import service as ledger
from cpa_tax.tax_rules.loader import default_rulebook
from cpa_tax.web import routes as web


@asynccontextmanager
async def lifespan(_: FastAPI):
    dbs.init_db()
    yield


app = FastAPI(title="CPA Tax Platform", version="0.1.0", lifespan=lifespan)
outbox = OutboxNotifier()   # dev notifier; production wires SMTP/SES


def money(value):
    """Serialize Decimals as strings. FastAPI would otherwise turn them into
    floats in plain-dict responses, and money must never pass through a float."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: money(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [money(v) for v in value]
    return value


def db() -> Iterator[Session]:
    with dbs.SessionLocal() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def current_user(authorization: str = Header(default=""), session: Session = Depends(db)) -> User:
    token = authorization.removeprefix("Bearer ").strip()
    user = svc.user_for_token(session, token) if token else None
    if user is None:
        raise HTTPException(401, "missing or invalid bearer token")
    return user


@app.exception_handler(svc.NotFound)
def _nf(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, status_code=404)


@app.exception_handler(svc.Forbidden)
def _fb(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, status_code=403)


@app.exception_handler(svc.InvalidRequest)
@app.exception_handler(ledger.UnbalancedEntry)
def _bad(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, status_code=422)


@app.get("/health")
def health():
    return {"ok": True}


# ---------- firm and users ----------

@app.post("/firms", response_model=s.TokenOut, status_code=201)
def signup(body: s.FirmSignup, session: Session = Depends(db)):
    firm, user, token = svc.create_firm_with_admin(session, body.firm_name, body.admin_email, body.admin_name)
    return s.TokenOut(user_id=user.id, firm_id=firm.id, api_token=token)


@app.post("/users", response_model=s.TokenOut, status_code=201)
def add_user(body: s.UserCreate, user: User = Depends(current_user), session: Session = Depends(db)):
    new, token = svc.create_user(session, user, body.email, body.name, body.role, body.client_id)
    return s.TokenOut(user_id=new.id, firm_id=new.firm_id, api_token=token)


@app.post("/signup/business", status_code=201)
def signup_business(body: s.BusinessSignup, session: Session = Depends(db)):
    """A small business signs itself up: no CPA firm needed."""
    firm, client, user, token = svc.signup_business(session, **body.model_dump())
    return {"firm_id": firm.id, "client_id": client.id, "user_id": user.id, "api_token": token}


@app.post("/login")
def login(body: s.Login, session: Session = Depends(db)):
    user = svc.authenticate(session, body.email, body.password)
    if user is None:
        raise HTTPException(401, "wrong email or password")
    token = svc.issue_token(session, user)
    return {"user_id": user.id, "client_id": user.client_id, "api_token": token}


# ---------- clients ----------

@app.post("/clients", response_model=s.ClientOut, status_code=201)
def create_client(body: s.ClientCreate, user: User = Depends(current_user), session: Session = Depends(db)):
    c = svc.create_client(session, user, body.legal_name, body.ein, body.home_state, body.deposit_schedule,
                          [sa.model_dump() for sa in body.state_accounts], body.entity_type)
    session.refresh(c)
    return c


@app.get("/clients", response_model=list[s.ClientOut])
def list_clients(user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.list_clients(session, user)


@app.put("/clients/{client_id}/states", response_model=s.StateAccountOut)
def put_state(client_id: int, body: s.StateAccountIn, user: User = Depends(current_user), session: Session = Depends(db)):
    data = body.model_dump()
    return svc.upsert_state_account(session, user, client_id, data.pop("state"), **data)


# ---------- employees ----------

@app.post("/clients/{client_id}/employees", response_model=s.EmployeeOut, status_code=201)
def create_employee(client_id: int, body: s.EmployeeCreate, user: User = Depends(current_user), session: Session = Depends(db)):
    data = body.model_dump()
    w4 = data.pop("w4")
    return svc.create_employee(session, user, client_id, w4=w4, **data)


@app.get("/clients/{client_id}/employees", response_model=list[s.EmployeeOut])
def list_employees(client_id: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.list_employees(session, user, client_id)


@app.get("/employees/{employee_id}", response_model=s.EmployeeOut)
def get_employee(employee_id: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.get_employee(session, user, employee_id)


@app.patch("/employees/{employee_id}", response_model=s.EmployeeOut)
def update_employee(employee_id: int, body: s.EmployeeUpdate, user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.update_employee(session, user, employee_id, **body.model_dump(exclude_unset=True))


@app.post("/employees/{employee_id}/w4", status_code=201)
def new_w4(employee_id: int, body: s.W4Version, user: User = Depends(current_user), session: Session = Depends(db)):
    cert = svc.add_w4(session, user, employee_id, body.effective_from, body.w4.model_dump())
    return {"id": cert.id, "effective_from": cert.effective_from}


# ---------- payroll ----------

@app.post("/clients/{client_id}/pay-runs", response_model=s.PayRunOut, status_code=201)
def create_pay_run(client_id: int, body: s.PayRunCreate, user: User = Depends(current_user), session: Session = Depends(db)):
    run = svc.create_pay_run(session, user, client_id, body.period_start, body.period_end, body.pay_date,
                             [i.model_dump() for i in body.items])
    session.refresh(run)
    return run


@app.get("/pay-runs/{run_id}", response_model=s.PayRunOut)
def get_pay_run(run_id: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.get_pay_run(session, user, run_id)


@app.post("/pay-runs/{run_id}/approve", response_model=s.PayRunOut)
def approve(run_id: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.approve_pay_run(session, user, run_id)


# ---------- ledger ----------

@app.post("/clients/{client_id}/journal-entries", status_code=201)
def journal(client_id: int, body: s.JournalEntryIn, user: User = Depends(current_user), session: Session = Depends(db)):
    svc.require_role(user, *svc.WRITE_ROLES)
    client = svc.get_client(session, user, client_id)
    e = ledger.post_entry(session, client, body.entry_date, body.memo,
                          [(ln.account, ln.debit, ln.credit, ln.memo) for ln in body.lines])
    return {"id": e.id}


@app.post("/clients/{client_id}/bank-import", status_code=201)
def bank_import(client_id: int, csv_text: str = Body(..., media_type="text/csv"),
                user: User = Depends(current_user), session: Session = Depends(db)):
    svc.require_role(user, *svc.WRITE_ROLES)
    client = svc.get_client(session, user, client_id)
    return {"imported": len(ledger.import_bank_csv(session, client, csv_text))}


@app.get("/clients/{client_id}/reports/trial-balance")
def trial_balance(client_id: int, as_of: dt.date, user: User = Depends(current_user), session: Session = Depends(db)):
    client = svc.get_client(session, user, client_id)
    rows = ledger.trial_balance(session, client, as_of)
    return money({"as_of": as_of.isoformat(), "rows": [vars(r) for r in rows],
                  "total_debit": sum(r.debit for r in rows), "total_credit": sum(r.credit for r in rows)})


@app.get("/clients/{client_id}/reports/income-statement")
def income_statement(client_id: int, start: dt.date, end: dt.date, user: User = Depends(current_user), session: Session = Depends(db)):
    client = svc.get_client(session, user, client_id)
    r = ledger.income_statement(session, client, start, end)
    return money({**r, "rows": [vars(b) | {"net": b.net} for b in r["rows"]]})


@app.get("/clients/{client_id}/reports/balance-sheet")
def balance_sheet(client_id: int, as_of: dt.date, user: User = Depends(current_user), session: Session = Depends(db)):
    client = svc.get_client(session, user, client_id)
    r = ledger.balance_sheet(session, client, as_of)
    return money({**r, "rows": [vars(b) | {"net": b.net} for b in r["rows"]]})


# ---------- forms ----------

@app.get("/clients/{client_id}/forms/w2/{year}")
def w2(client_id: int, year: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return money(forms.w2_for_year(session, svc.get_client(session, user, client_id), year))


@app.get("/clients/{client_id}/forms/w3/{year}")
def w3(client_id: int, year: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return money(forms.w3_for_year(session, svc.get_client(session, user, client_id), year))


@app.get("/clients/{client_id}/forms/941/{year}/{quarter}")
def f941(client_id: int, year: int, quarter: int, user: User = Depends(current_user), session: Session = Depends(db)):
    if quarter not in (1, 2, 3, 4):
        raise HTTPException(422, "quarter must be 1-4")
    return money(forms.form_941(session, svc.get_client(session, user, client_id), year, quarter))


@app.get("/clients/{client_id}/forms/state/{state}/{year}/{quarter}")
def state_report(client_id: int, state: str, year: int, quarter: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return money(forms.state_quarterly_wage_report(session, svc.get_client(session, user, client_id), state.upper(), year, quarter))


@app.get("/clients/{client_id}/forms/nv-mbt/{year}/{quarter}")
def nv_mbt(client_id: int, year: int, quarter: int, health_benefits: Decimal = Decimal(0),
           user: User = Depends(current_user), session: Session = Depends(db)):
    return money(forms.nv_modified_business_tax(session, svc.get_client(session, user, client_id), year, quarter, health_benefits))


# ---------- contractors and 1099-NEC ----------

@app.post("/clients/{client_id}/contractors", response_model=s.ContractorOut, status_code=201)
def create_contractor(client_id: int, body: s.ContractorCreate, user: User = Depends(current_user), session: Session = Depends(db)):
    return con.create_contractor(session, user, client_id, **body.model_dump())


@app.get("/clients/{client_id}/contractors", response_model=list[s.ContractorOut])
def list_contractors(client_id: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return con.list_contractors(session, user, client_id)


@app.post("/contractors/{contractor_id}/w9", response_model=s.ContractorOut)
def w9(contractor_id: int, body: s.W9In, user: User = Depends(current_user), session: Session = Depends(db)):
    return con.record_w9(session, user, contractor_id, **body.model_dump())


@app.post("/contractors/{contractor_id}/payments", response_model=s.ContractorPaymentOut, status_code=201)
def pay_contractor(contractor_id: int, body: s.ContractorPaymentIn, user: User = Depends(current_user), session: Session = Depends(db)):
    return con.record_payment(session, user, contractor_id, **body.model_dump())


@app.get("/clients/{client_id}/contractors/summary/{year}")
def contractor_summary(client_id: int, year: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return money(con.contractor_summary(session, user, client_id, year))


@app.get("/clients/{client_id}/forms/1099-nec/{year}")
def f1099(client_id: int, year: int, user: User = Depends(current_user), session: Session = Depends(db)):
    return money(con.forms_1099_nec(session, user, client_id, year))


# ---------- owner's own taxes ----------

@app.put("/clients/{client_id}/owner-tax")
def put_owner_tax(client_id: int, body: s.OwnerTaxProfile, user: User = Depends(current_user), session: Session = Depends(db)):
    c = svc.update_owner_tax_profile(session, user, client_id, **body.model_dump(exclude_none=True))
    return money(c.owner_tax)


@app.get("/clients/{client_id}/owner-tax/{year}")
def owner_tax(client_id: int, year: int, as_of: dt.date | None = None, user: User = Depends(current_user), session: Session = Depends(db)):
    r = svc.owner_tax_overview(session, user, client_id, year, as_of)
    for k in ("self_employment_tax", "estimated_tax_plan"):
        if r[k] is not None:
            r[k] = dataclasses.asdict(r[k])
    r["as_of"] = r["as_of"].isoformat()
    return money(_dates(r))


def _dates(v):
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _dates(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dates(x) for x in v]
    return v


@app.get("/clients/{client_id}/todo")
def todo(client_id: int, today: dt.date | None = None, user: User = Depends(current_user), session: Session = Depends(db)):
    """Plain-language to-do list: upcoming deadlines and missing information."""
    return money(_dates(svc.todo(session, user, client_id, today or dt.date.today())))


# ---------- deadlines ----------

@app.post("/clients/{client_id}/deadlines/generate/{year}", response_model=list[s.DeadlineOut])
def gen_deadlines(client_id: int, year: int, user: User = Depends(current_user), session: Session = Depends(db)):
    svc.require_role(user, *svc.WRITE_ROLES)
    return svc.generate_deadlines(session, user, client_id, year)


@app.get("/deadlines", response_model=list[s.DeadlineOut])
def deadlines(start: dt.date, end: dt.date, client_id: int | None = None,
              user: User = Depends(current_user), session: Session = Depends(db)):
    return svc.list_deadlines(session, user, start, end, client_id)


@app.post("/admin/run-reminders")
def run_reminders(today: dt.date | None = None, user: User = Depends(current_user), session: Session = Depends(db)):
    """Normally a daily cron job; exposed for the MVP so it can be triggered and inspected."""
    svc.require_role(user, *svc.ADMIN_ROLES)
    sent = send_due_reminders(session, today or dt.date.today(), outbox)
    return {"sent": sent, "outbox": outbox.sent[-sent:] if sent else []}


# ---------- tax rules ----------

@app.get("/tax-rules")
def tax_rules(on: dt.date, jurisdiction: str | None = None, _: User = Depends(current_user)):
    """Every rule in effect on a date, with parameters and citations."""
    book = default_rulebook()
    out = []
    for code, rule in sorted(book.rules.items()):
        if jurisdiction and rule.jurisdiction != jurisdiction.upper():
            continue
        try:
            r = book.get(code, on)
        except LookupError:
            continue
        out.append({"ref": r.ref, "name": rule.name, "payer": rule.payer, "method": rule.method,
                    "params": r.params, "citations": [vars(c) for c in r.version.citations],
                    "notes": r.version.notes})
    return money(out)


web.install(app)
