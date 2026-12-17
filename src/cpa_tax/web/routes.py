"""Server-rendered web app for small businesses (and their accountants).

Plain HTML forms over the same service layer as the JSON API. The login
token lives in an HttpOnly, SameSite=Lax cookie; every write is a POST.
"""

from __future__ import annotations

import datetime as dt
import io
import os
import re
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax import contractors as con
from cpa_tax import filings
from cpa_tax import services as svc
from cpa_tax.db import session as dbs
from cpa_tax.db.models import Client, Deadline, PayRun, PayStub, User
from cpa_tax.forms import service as forms
from cpa_tax.ledger import service as ledger
from cpa_tax.payroll.engine import SUPPORTED_STATES
from cpa_tax.security.crypto import decrypt

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(prefix="/app", include_in_schema=False)
COOKIE = "cpa_session"

STATE_NAMES = {"AK": "Alaska", "FL": "Florida", "NH": "New Hampshire", "NV": "Nevada", "SD": "South Dakota",
               "TN": "Tennessee", "TX": "Texas", "WA": "Washington", "WY": "Wyoming"}
ENTITY_NAMES = {"sole_prop": "Sole proprietor", "single_member_llc": "Single-member LLC",
                "partnership": "Partnership / multi-member LLC", "s_corp": "S corporation", "c_corp": "C corporation"}
EMPLOYMENT_NAMES = {"full_time": "Full-time", "part_time": "Part-time", "seasonal": "Seasonal", "temporary": "Temporary"}
FREQ_NAMES = {"weekly": "Weekly", "biweekly": "Every two weeks", "semimonthly": "Twice a month", "monthly": "Monthly"}
FILING_NAMES = {"single": "Single", "mfj": "Married filing jointly", "mfs": "Married filing separately",
                "hoh": "Head of household"}
CON_TYPES = {"individual": "Individual", "sole_prop": "Sole proprietor", "llc": "LLC", "partnership": "Partnership",
             "corporation": "Corporation (Inc./Corp.)"}
PAY_METHODS = {"check": "Check", "ach": "Bank transfer (ACH)", "zelle": "Zelle", "cash": "Cash", "wire": "Wire",
               "card": "Credit / debit card", "third_party_network": "PayPal / Venmo business etc."}
PERIODS = {"weekly": 52, "biweekly": 26, "semimonthly": 24, "monthly": 12}
WARNINGS_ZH = [
    (re.compile(r"^(\w+): no assigned rate on file, used default (.+)$"), "{0}: your rate isn't set, so the new-employer default {1} was used. Enter it in Settings."),
    (re.compile(r"^(\w+): hourly rates not configured for this client, skipped$"), "{0}: hourly rates aren't set, so this wasn't calculated. Enter them in Settings."),
    (re.compile(r"^(\w+): no rule version effective on (.+)$"), "{0}: no rule in effect on {1}, so this wasn't calculated."),
    (re.compile(r"^net pay is negative"), "Deductions are more than the pay, so net pay is negative. Check the deductions."),
]
TAX_NAMES = {"FIT": "Federal income tax", "SS": "Social Security", "MEDICARE": "Medicare",
             "ADDL_MEDICARE": "Additional Medicare", "FUTA": "Federal unemployment (FUTA)"}


def _money(v) -> str:
    if v is None or v == "":
        return "—"
    v = Decimal(str(v))
    return f"-${-v:,.2f}" if v < 0 else f"${v:,.2f}"


def _warning(text: str) -> str:
    for pattern, zh in WARNINGS_ZH:
        if m := pattern.match(text):
            return zh.format(*(_tax_name(g) if i == 0 else g for i, g in enumerate(m.groups())))
    return text


def _rate_from_form(f) -> Decimal:
    """Hourly: the hourly rate. Salary: owners think in yearly pay, the engine stores pay per period."""
    rate = dec(f.get("pay_rate"))
    if f.get("pay_type") == "salary":
        rate = (rate / PERIODS.get(f.get("pay_frequency", ""), 26)).quantize(Decimal("0.01"))
    return rate


def _tax_name(code: str) -> str:
    if code in TAX_NAMES:
        return TAX_NAMES[code]
    st, _, kind = code.partition("_")
    return {"SUI": f"{st} unemployment insurance", "SUI_EE": f"{st} unemployment insurance (employee)",
            "PFML": "WA Paid Family & Medical Leave", "CARES": "WA Cares", "LNI": "WA L&I workers' comp",
            "MBT": "NV Modified Business Tax"}.get(kind, code)


templates.env.filters["money"] = _money
templates.env.filters["taxname"] = _tax_name
templates.env.filters["warning"] = _warning
templates.env.globals["desktop_mode"] = lambda: os.environ.get("CPA_TAX_DESKTOP") == "1"
templates.env.globals.update(STATE_NAMES=STATE_NAMES, ENTITY_NAMES=ENTITY_NAMES, EMPLOYMENT_NAMES=EMPLOYMENT_NAMES,
                             FREQ_NAMES=FREQ_NAMES, PERIODS=PERIODS, FILING_NAMES=FILING_NAMES, CON_TYPES=CON_TYPES,
                             PAY_METHODS=PAY_METHODS, STATES=sorted(SUPPORTED_STATES))


# ---------- plumbing ----------

def db() -> Iterator[Session]:
    with dbs.SessionLocal() as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


class LoginRequired(Exception):
    pass


def web_user(request: Request, session: Session = Depends(db)) -> User:
    token = request.cookies.get(COOKIE)
    user = svc.user_for_token(session, token) if token else None
    if user is None:
        raise LoginRequired()
    return user


def current_client(session: Session, user: User, request: Request) -> Client:
    """A business user has one client. A CPA user picks one (?client=ID, remembered in a cookie)."""
    if user.client_id:
        return svc.get_client(session, user, user.client_id)
    wanted = request.query_params.get("client") or request.cookies.get("cpa_client")
    clients = svc.list_clients(session, user)
    if not clients:
        raise svc.InvalidRequest("No business set up under this account yet")
    for c in clients:
        if wanted and str(c.id) == str(wanted):
            return c
    return clients[0]


def render(request: Request, name: str, user: User | None = None, client: Client | None = None,
           status_code: int = 200, **ctx) -> HTMLResponse:
    flash = request.query_params.get("msg")
    nav = name.split(".")[0]
    ctx.setdefault("page_title", PAGE_TITLES.get(nav))
    return templates.TemplateResponse(request, name, {"user": user, "client": client, "flash": flash,
                                                      "nav": nav, **ctx}, status_code=status_code)


PAGE_TITLES = {"home": "Home", "employees": "Employees", "employee_form": "Employee", "employee_detail": "Employee",
               "payroll": "Payroll", "payroll_detail": "Pay run", "stub": "Pay stub", "contractors": "Contractors",
               "contractor_detail": "Contractor", "taxes": "Taxes & filings", "filing": "Filing", "w2": "W-2",
               "f941": "Form 941", "f1099": "1099-NEC", "state_report": "State report", "books": "Books",
               "settings": "Settings", "login": "Sign in", "signup": "Create your account"}


def go(path: str, msg: str | None = None) -> RedirectResponse:
    if msg:
        path += ("&" if "?" in path else "?") + "msg=" + quote(msg)
    return RedirectResponse(path, status_code=303)


def dec(v, default="0") -> Decimal:
    v = (v or "").replace("$", "").replace(",", "").strip() or default
    try:
        return Decimal(v)
    except InvalidOperation:
        raise svc.InvalidRequest(f"\"{v}\" is not a valid amount") from None


def date(v) -> dt.date | None:
    return dt.date.fromisoformat(v) if v else None


def today(request: Request) -> dt.date:
    """?today=YYYY-MM-DD lets a demo or test pin the date."""
    t = request.query_params.get("today") or request.cookies.get("cpa_today")
    return dt.date.fromisoformat(t) if t else dt.date.today()


# ---------- sign up, log in ----------

@router.get("/signup")
def signup_form(request: Request):
    return render(request, "signup.html", form={})


@router.post("/signup")
async def signup(request: Request, session: Session = Depends(db)):
    f = dict(await request.form())
    try:
        _, _, user, _ = svc.signup_business(
            session, business_name=f.get("business_name", "").strip(), owner_name=f.get("owner_name", "").strip(),
            email=f.get("email", ""), password=f.get("password", ""), state=f.get("state", ""),
            entity_type=f.get("entity_type", "single_member_llc"), ein=f.get("ein") or None,
            deposit_schedule=f.get("deposit_schedule", "monthly"))
    except svc.InvalidRequest as e:
        session.rollback()
        return render(request, "signup.html", form=f, error=str(e), status_code=422)
    token = svc.issue_token(session, user)
    resp = go("/app", "You're signed up. Start by adding your first employee.")
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return resp


@router.get("/login")
def login_form(request: Request, session: Session = Depends(db)):
    if desktop_mode() and session.scalar(select(User.id).limit(1)) is None:
        return go("/app/signup")        # first start of the desktop app: nothing to sign in to yet
    return render(request, "login.html")


@router.post("/login")
async def login(request: Request, session: Session = Depends(db)):
    f = await request.form()
    user = svc.authenticate(session, f.get("email", ""), f.get("password", ""))
    if user is None:
        return render(request, "login.html", error="Wrong email or password", status_code=401)
    resp = go("/app")
    resp.set_cookie(COOKIE, svc.issue_token(session, user), httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return resp


@router.post("/logout")
def logout(request: Request, session: Session = Depends(db)):
    if token := request.cookies.get(COOKIE):
        svc.revoke_token(session, token)
    resp = go("/app/login")
    resp.delete_cookie(COOKIE)
    return resp


# ---------- home ----------

@router.get("")
def home(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    t = today(request)
    svc.generate_deadlines(session, user, client.id, t.year)
    if t.month == 12:
        svc.generate_deadlines(session, user, client.id, t.year + 1)
    todo = svc.todo(session, user, client.id, t, days=45)
    emps = [e for e in svc.list_employees(session, user, client.id) if e.termination_date is None]
    runs = list(session.scalars(select(PayRun).where(PayRun.client_id == client.id).order_by(PayRun.pay_date.desc()).limit(5)))
    pl = ledger.income_statement(session, client, dt.date(t.year, 1, 1), t)
    ytd_wages = sum((Decimal(s.gross) for r in session.scalars(select(PayRun).where(
        PayRun.client_id == client.id, PayRun.status == "approved", PayRun.pay_date >= dt.date(t.year, 1, 1)))
        for s in r.stubs), Decimal(0))
    approved = session.scalar(select(PayRun.id).where(PayRun.client_id == client.id, PayRun.status == "approved")
                              .limit(1))
    filed = session.scalar(select(Deadline.id).where(Deadline.client_id == client.id, Deadline.status == "done")
                           .limit(1))
    setup = [
        ("Add your company's EIN", "/app/settings", bool(client.ein_last4)),
        ("Enter your state unemployment rate", "/app/settings",
         any(a.sui_rate is not None for a in client.state_accounts)),
        ("Add your first employee", "/app/employees/new", bool(emps)),
        ("Run and approve your first payroll", "/app/payroll", approved is not None),
        ("Pay or file your first tax item", "/app/taxes", filed is not None),
    ]
    return render(request, "home.html", user, client, todo=todo, employees=emps, runs=runs, pl=pl,
                  ytd_wages=ytd_wages, today=t, clients=svc.list_clients(session, user), setup=setup)


# ---------- employees ----------

@router.get("/employees")
def employees(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    return render(request, "employees.html", user, client, employees=svc.list_employees(session, user, client.id))


@router.get("/employees/new")
def employee_new(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    return render(request, "employee_form.html", user, client, form={"work_state": client.home_state}, emp=None)


def _w4_from_form(f) -> dict:
    return {
        "filing_status": f.get("filing_status", "single"),
        "form_version": f.get("form_version", "2020"),
        "step2_checkbox": bool(f.get("step2_checkbox")),
        "dependents_credit": str(dec(f.get("dependents_credit"))),
        "other_income": str(dec(f.get("other_income"))),
        "deductions": str(dec(f.get("w4_deductions"))),
        "extra_withholding": str(dec(f.get("extra_withholding"))),
        "allowances": int(f.get("allowances") or 0),
        "exempt": bool(f.get("exempt")),
    }


@router.post("/employees/new")
async def employee_create(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    f = dict(await request.form())
    try:
        emp = svc.create_employee(
            session, user, client.id, first_name=f.get("first_name", "").strip(), last_name=f.get("last_name", "").strip(),
            ssn=f.get("ssn", ""), work_state=f.get("work_state", ""), resident_state=f.get("resident_state") or None,
            pay_type=f.get("pay_type", ""), pay_rate=_rate_from_form(f), pay_frequency=f.get("pay_frequency", ""),
            hire_date=date(f.get("hire_date")) or dt.date.today(), employment_type=f.get("employment_type", "full_time"),
            job_title=f.get("job_title") or None, email=f.get("email") or None,
            address={k: f.get(k, "") for k in ("street", "city", "state", "zip")},
            exemptions=["WA_CARES"] if f.get("wa_cares_exempt") else [], w4=_w4_from_form(f))
    except (svc.InvalidRequest, ValueError) as e:
        session.rollback()
        return render(request, "employee_form.html", user, client, form=f, emp=None, error=str(e), status_code=422)
    return go(f"/app/employees/{emp.id}", f"Added {emp.first_name} {emp.last_name}. New hires must be reported to the state within 20 days; it's on your to-do list.")


@router.get("/employees/{emp_id}")
def employee_detail(emp_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    emp = svc.get_employee(session, user, emp_id)
    client = svc.get_client(session, user, emp.client_id)
    stubs = list(session.scalars(select(PayStub).where(PayStub.employee_id == emp.id).order_by(PayStub.pay_date.desc())))
    return render(request, "employee_detail.html", user, client, emp=emp, stubs=stubs,
                  w4=svc.w4_on(emp, dt.date.max), form={})


@router.post("/employees/{emp_id}")
async def employee_update(emp_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    f = dict(await request.form())
    changes = {k: f[k] for k in ("first_name", "last_name", "job_title", "email", "employment_type", "pay_type",
                                 "pay_frequency", "work_state", "resident_state") if f.get(k)}
    if f.get("pay_rate"):
        changes["pay_rate"] = _rate_from_form(f)
    changes["termination_date"] = date(f.get("termination_date"))
    try:
        svc.update_employee(session, user, emp_id, **changes)
    except svc.InvalidRequest as e:
        session.rollback()
        return go(f"/app/employees/{emp_id}", f"Not saved: {e}")
    return go(f"/app/employees/{emp_id}", "Saved. Takes effect from the next payroll.")


@router.post("/employees/{emp_id}/w4")
async def employee_w4(emp_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    f = dict(await request.form())
    try:
        svc.add_w4(session, user, emp_id, date(f.get("effective_from")) or dt.date.today(), _w4_from_form(f))
    except (svc.InvalidRequest, ValueError) as e:
        session.rollback()
        return go(f"/app/employees/{emp_id}", f"Not saved: {e}")
    return go(f"/app/employees/{emp_id}", "New W-4 saved. Earlier versions are kept for recalculating past pay.")


# ---------- payroll ----------

@router.get("/payroll")
def payroll(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    runs = list(session.scalars(select(PayRun).where(PayRun.client_id == client.id).order_by(PayRun.pay_date.desc())))
    emps = [e for e in svc.list_employees(session, user, client.id) if e.termination_date is None]
    t = today(request)
    last = runs[0] if runs else None
    if last:
        days = {"weekly": 7, "biweekly": 14}.get(emps[0].pay_frequency if emps else "biweekly", 14)
        start, end = last.period_end + dt.timedelta(days=1), last.period_end + dt.timedelta(days=days)
        pay = last.pay_date + dt.timedelta(days=days)
    else:
        end = t - dt.timedelta(days=1)
        start, pay = end - dt.timedelta(days=13), t + dt.timedelta(days=2)
    return render(request, "payroll.html", user, client, runs=runs, employees=emps,
                  suggest={"period_start": start, "period_end": end, "pay_date": pay})


@router.post("/payroll")
async def payroll_create(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    f = await request.form()
    items = []
    for emp in svc.list_employees(session, user, client.id):
        if emp.termination_date is not None:
            continue
        pre = f"e{emp.id}_"
        deductions = []
        if dec(f.get(pre + "k401")):
            deductions.append({"code": "401k", "amount": dec(f.get(pre + "k401")), "kind": "pretax_401k"})
        if dec(f.get(pre + "health")):
            deductions.append({"code": "health", "amount": dec(f.get(pre + "health")), "kind": "section125"})
        hours, ot, bonus = dec(f.get(pre + "hours")), dec(f.get(pre + "ot")), dec(f.get(pre + "bonus"))
        if emp.pay_type == "hourly" and not (hours or ot or bonus):
            continue   # no work this period: no stub, so they don't count on 941 line 1
        items.append({"employee_id": emp.id, "hours": hours, "overtime_hours": ot, "bonus": bonus, "deductions": deductions})
    if not items:
        return go("/app/payroll", "Not calculated: nobody has hours or pay this period.")
    try:
        run = svc.create_pay_run(session, user, client.id, date(f.get("period_start")), date(f.get("period_end")),
                                 date(f.get("pay_date")), items)
    except (svc.InvalidRequest, ValueError, TypeError) as e:
        session.rollback()
        return go("/app/payroll", f"Not calculated: {e}")
    return go(f"/app/payroll/{run.id}")


@router.get("/payroll/{run_id}")
def payroll_detail(run_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    run = svc.get_pay_run(session, user, run_id)
    client = svc.get_client(session, user, run.client_id)
    names = {e.id: e for e in svc.list_employees(session, user, client.id)}
    rows, tot = [], {"gross": Decimal(0), "ee": Decimal(0), "er": Decimal(0), "net": Decimal(0), "ded": Decimal(0)}
    for s in run.stubs:
        ee = sum((Decimal(ln.amount) for ln in s.lines if ln.kind == "tax" and ln.payer == "employee"), Decimal(0))
        er = sum((Decimal(ln.amount) for ln in s.lines if ln.kind == "tax" and ln.payer == "employer"), Decimal(0))
        ded = sum((Decimal(ln.amount) for ln in s.lines if ln.kind == "deduction"), Decimal(0))
        def by(code, stub=s):
            return sum((Decimal(ln.amount) for ln in stub.lines if ln.kind == "tax" and ln.payer == "employee" and ln.code == code), Decimal(0))
        rows.append({"stub": s, "emp": names.get(s.employee_id), "fit": by("FIT"), "ss": by("SS"),
                     "med": by("MEDICARE") + by("ADDL_MEDICARE"), "state": ee - by("FIT") - by("SS") - by("MEDICARE") - by("ADDL_MEDICARE"),
                     "ee": ee, "er": er, "ded": ded})
        tot["gross"] += Decimal(s.gross); tot["ee"] += ee; tot["er"] += er; tot["net"] += Decimal(s.net_pay); tot["ded"] += ded  # noqa: E702
    deposit = sum((Decimal(ln.amount) for s in run.stubs for ln in s.lines
                   if ln.kind == "tax" and ln.code in ("FIT", "SS", "MEDICARE", "ADDL_MEDICARE")), Decimal(0))
    return render(request, "payroll_detail.html", user, client, run=run, rows=rows, tot=tot, deposit=deposit)


@router.post("/payroll/{run_id}/approve")
def payroll_approve(run_id: int, user: User = Depends(web_user), session: Session = Depends(db)):
    try:
        svc.approve_pay_run(session, user, run_id)
    except svc.InvalidRequest as e:
        return go(f"/app/payroll/{run_id}", str(e))
    return go(f"/app/payroll/{run_id}", "Payroll approved: pay stubs are ready, the books are updated and tax deposits are on your to-do list.")


@router.post("/payroll/{run_id}/delete")
def payroll_delete(run_id: int, user: User = Depends(web_user), session: Session = Depends(db)):
    svc.delete_draft_pay_run(session, user, run_id)
    return go("/app/payroll", "Draft deleted.")


@router.get("/stubs/{stub_id}")
def stub(stub_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    s = session.get(PayStub, stub_id)
    if s is None or s.firm_id != user.firm_id:
        raise svc.NotFound("Pay stub not found")
    emp = svc.get_employee(session, user, s.employee_id)
    client = svc.get_client(session, user, emp.client_id)
    ytd = list(session.scalars(select(PayStub).join(PayRun).where(
        PayStub.employee_id == emp.id, PayRun.status == "approved",
        PayStub.pay_date >= dt.date(s.pay_date.year, 1, 1), PayStub.pay_date <= s.pay_date)))
    ytd_by: dict[str, Decimal] = {}
    for st in ytd:
        for ln in st.lines:
            if ln.kind == "tax" and ln.payer == "employee":
                ytd_by[ln.code] = ytd_by.get(ln.code, Decimal(0)) + Decimal(ln.amount)
    return render(request, "stub.html", user, client, s=s, emp=emp, ytd_by=ytd_by,
                  ytd_gross=sum((Decimal(x.gross) for x in ytd), Decimal(0)),
                  ytd_net=sum((Decimal(x.net_pay) for x in ytd), Decimal(0)))


# ---------- contractors ----------

@router.get("/contractors")
def contractors(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    year = int(request.query_params.get("year") or today(request).year)
    return render(request, "contractors.html", user, client, year=year,
                  rows=con.contractor_summary(session, user, client.id, year), form={})


@router.post("/contractors")
async def contractor_create(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    f = dict(await request.form())
    try:
        c = con.create_contractor(session, user, client.id, name=f.get("name", "").strip(),
                                  business_name=f.get("business_name") or None, entity_type=f.get("entity_type", "individual"),
                                  tin=f.get("tin") or None, tin_type=f.get("tin_type") or None,
                                  w9_received_on=date(f.get("w9_received_on")), is_attorney=bool(f.get("is_attorney")),
                                  email=f.get("email") or None)
    except svc.InvalidRequest as e:
        session.rollback()
        return go("/app/contractors", f"Not saved: {e}")
    return go(f"/app/contractors/{c.id}", f"Added {c.name}.")


@router.get("/contractors/{cid}")
def contractor_detail(cid: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    c = con.get_contractor(session, user, cid)
    client = svc.get_client(session, user, c.client_id)
    year = today(request).year
    summary = next((r for r in con.contractor_summary(session, user, client.id, year) if r["contractor_id"] == c.id), None)
    return render(request, "contractor_detail.html", user, client, c=c, summary=summary, year=year, today=today(request))


@router.post("/contractors/{cid}/payments")
async def contractor_pay(cid: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    f = dict(await request.form())
    try:
        p = con.record_payment(session, user, cid, paid_on=date(f.get("paid_on")) or dt.date.today(),
                               amount=dec(f.get("amount")), method=f.get("method", "check"), memo=f.get("memo") or None)
    except svc.InvalidRequest as e:
        session.rollback()
        return go(f"/app/contractors/{cid}", f"Not saved: {e}")
    msg = "Payment recorded."
    if p.backup_withholding:
        msg += f" No W-9, so {_money(p.backup_withholding)} (24%) was withheld; report it to the IRS on Form 945."
    return go(f"/app/contractors/{cid}", msg)


@router.post("/contractors/{cid}/w9")
async def contractor_w9(cid: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    f = dict(await request.form())
    try:
        con.record_w9(session, user, cid, tin=f.get("tin", ""), tin_type=f.get("tin_type") or None,
                      received_on=date(f.get("received_on")) or dt.date.today())
    except svc.InvalidRequest as e:
        session.rollback()
        return go(f"/app/contractors/{cid}", f"Not saved: {e}")
    return go(f"/app/contractors/{cid}", "W-9 saved. Future payments won't have 24% withheld.")


# ---------- taxes and forms ----------

@router.get("/taxes")
def taxes(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    t = today(request)
    year = int(request.query_params.get("year") or t.year)
    svc.generate_deadlines(session, user, client.id, year)
    items = []
    for d in svc.list_deadlines(session, user, dt.date(year, 1, 1), dt.date(year + 1, 4, 30), client.id):
        p = filings.build(session, user, client, d, t)
        items.append({"d": d, "title": p.title, "plain": p.plain, "past": d.due_date < t, "amount": p.amount_due})
    owner = svc.owner_tax_overview(session, user, client.id, year, t)
    return render(request, "taxes.html", user, client, year=year, items=items, owner=owner, today=t)


def _deadline(session: Session, user: User, deadline_id: int):
    d = session.get(Deadline, deadline_id)
    if d is None or d.firm_id != user.firm_id:
        raise svc.NotFound("Deadline not found")
    return d, svc.get_client(session, user, d.client_id)


@router.get("/deadlines/{deadline_id}")
def deadline_detail(deadline_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    d, client = _deadline(session, user, deadline_id)
    p = filings.build(session, user, client, d, today(request))
    return render(request, "filing.html", user, client, p=p, d=d, METHODS=filings.METHODS, past=d.due_date < today(request))


@router.get("/deadlines/{deadline_id}/download")
def deadline_download(deadline_id: int, request: Request, fmt: str = "csv", user: User = Depends(web_user),
                      session: Session = Depends(db)):
    d, client = _deadline(session, user, deadline_id)
    p = filings.build(session, user, client, d, today(request))
    if fmt == "pdf":
        body, media = filings.to_pdf(client, p), "application/pdf"
    else:
        fmt, body, media = "csv", filings.to_csv(client, p), "text/csv; charset=utf-8"
    svc.audit(session, user, "download", "filing", d.id)
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{p.slug}.{fmt}"'})


@router.get("/taxes/{year}/all.zip")
def taxes_zip(year: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    body = filings.year_zip(session, user, client, year, today(request))
    svc.audit(session, user, "download", "filings_zip", client.id)
    return Response(body, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="taxes-{year}.zip"'})


@router.get("/taxes/{year}/{kind}")
def taxes_kind(year: int, kind: str, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    """Shortcut from the forms bar: open this year's deadline of a given kind (940, 1099-NEC...)."""
    client = current_client(session, user, request)
    svc.generate_deadlines(session, user, client.id, year)
    d = session.scalar(select(Deadline).where(Deadline.client_id == client.id, Deadline.kind == kind,
                                              Deadline.period_label == str(year)))
    if d is None:
        return go(f"/app/taxes?year={year}", f"No {kind} for {year}.")
    return go(f"/app/deadlines/{d.id}")


@router.post("/taxes/owner")
async def owner_profile(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    f = dict(await request.form())
    year = f.get("year") or str(today(request).year)
    try:
        svc.update_owner_tax_profile(
            session, user, client.id, filing_status=f.get("filing_status", "single"),
            prior_year_tax=dec(f.get("prior_year_tax")), prior_year_agi=dec(f.get("prior_year_agi")),
            other_w2_wages=dec(f.get("other_w2_wages")), ownership_pct=dec(f.get("ownership_pct"), "100"),
            payments={year: [dec(f.get(f"paid{i}")) for i in range(1, 5)]})
    except svc.InvalidRequest as e:
        session.rollback()
        return go("/app/taxes", f"Not saved: {e}")
    return go("/app/taxes", "Saved.")


@router.post("/deadlines/{deadline_id}/done")
def deadline_done(deadline_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    svc.set_deadline_status(session, user, deadline_id, "done")
    return go(request.headers.get("referer", "/app/taxes").split("?")[0], "Marked done.")


@router.get("/forms/w2/{year}")
def w2(year: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    return render(request, "w2.html", user, client, year=year, w2s=forms.w2_for_year(session, client, year),
                  w3=forms.w3_for_year(session, client, year))


@router.get("/forms/941/{year}/{quarter}")
def f941(year: int, quarter: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    return render(request, "f941.html", user, client, f=forms.form_941(session, client, year, quarter))


@router.get("/forms/1099-nec/{year}")
def f1099(year: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    return render(request, "f1099.html", user, client, data=con.forms_1099_nec(session, user, client.id, year))


@router.get("/forms/state/{year}/{quarter}")
def state_form(year: int, quarter: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    names = {e.id: e for e in svc.list_employees(session, user, client.id)}
    reports = [forms.state_quarterly_wage_report(session, client, st, year, quarter)
               for st in sorted({e.work_state for e in names.values()})]
    return render(request, "state_report.html", user, client, reports=reports, names=names, year=year, quarter=quarter)


# ---------- books ----------

@router.get("/books")
def books(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    t = today(request)
    year = int(request.query_params.get("year") or t.year)
    end = min(t, dt.date(year, 12, 31))
    return render(request, "books.html", user, client, year=year, end=end,
                  pl=ledger.income_statement(session, client, dt.date(year, 1, 1), end),
                  bs=ledger.balance_sheet(session, client, end),
                  uncategorized=ledger.uncategorized(session, client),
                  accounts=ledger.expense_and_income_accounts(session, client))


@router.post("/books/import")
async def books_import(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    svc.require_role(user, *svc.WRITE_ROLES)
    client = current_client(session, user, request)
    f = await request.form()
    upload = f.get("file")
    text = (await upload.read()).decode("utf-8-sig") if upload and hasattr(upload, "read") else ""
    try:
        n = len(ledger.import_bank_csv(session, client, text))
    except (KeyError, ValueError) as e:
        session.rollback()
        return go("/app/books", f"Import failed: the CSV needs date, description and amount columns ({e})")
    return go("/app/books", f"Imported {n} transactions; duplicates were skipped.")


@router.post("/books/categorize/{entry_id}")
async def books_categorize(entry_id: int, request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    svc.require_role(user, *svc.WRITE_ROLES)
    client = current_client(session, user, request)
    f = await request.form()
    try:
        ledger.reclassify(session, client, entry_id, f.get("account", ""))
    except (KeyError, ValueError) as e:
        return go("/app/books", f"Not changed: {e}")
    return go("/app/books", "Categorized.")


# ---------- settings ----------

@router.get("/settings")
def settings(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    users = list(session.scalars(select(User).where(User.firm_id == user.firm_id)))
    return render(request, "settings.html", user, client, users=users,
                  sa={s.state: s for s in client.state_accounts}, new_token=request.query_params.get("token"),
                  data_folder=_data_folder(), can_manage_data=_can_manage_data(user))


@router.post("/settings")
async def settings_save(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    client = current_client(session, user, request)
    f = dict(await request.form())
    try:
        svc.update_client(session, user, client.id, legal_name=f.get("legal_name") or client.legal_name,
                          ein=f.get("ein") or None, entity_type=f.get("entity_type", client.entity_type),
                          deposit_schedule=f.get("deposit_schedule", client.deposit_schedule))
        for st in sorted({client.home_state} | {s.state for s in client.state_accounts}):
            rate = f.get(f"sui_rate_{st}")
            svc.upsert_state_account(
                session, user, client.id, st,
                sui_account_number=f.get(f"sui_acct_{st}") or None,
                sui_rate=dec(rate) / 100 if rate else None,
                employee_count=int(f.get(f"count_{st}") or 0),
                lni_employer_hourly=dec(f.get(f"lni_er_{st}")) if f.get(f"lni_er_{st}") else None,
                lni_employee_hourly=dec(f.get(f"lni_ee_{st}")) if f.get(f"lni_ee_{st}") else None)
    except (svc.InvalidRequest, ValueError) as e:
        session.rollback()
        return go("/app/settings", f"Not saved: {e}")
    return go("/app/settings", "Company details saved.")


@router.post("/settings/invite")
async def settings_invite(request: Request, user: User = Depends(web_user), session: Session = Depends(db)):
    f = dict(await request.form())
    try:
        new, _ = svc.create_user(session, user, f.get("email", ""), f.get("name", ""), f.get("role", "accountant"),
                                 client_id=user.client_id)
        temp = svc.reset_password_token(session, new)
    except (svc.InvalidRequest, svc.Forbidden) as e:
        session.rollback()
        return go("/app/settings", f"Invite failed: {e}")
    return go("/app/settings", f"Added {new.email}. Send them this temporary password to sign in: {temp}")


# ---------- this computer (desktop app) ----------

def desktop_mode() -> bool:
    return os.environ.get("CPA_TAX_DESKTOP") == "1"


def _data_folder() -> Path | None:
    folder = os.environ.get("CPA_TAX_DATA_DIR")
    return Path(folder) if folder and desktop_mode() else None


def _can_manage_data(user: User) -> bool:
    return user.role in ("business_owner", "cpa_admin")


@router.post("/quit")
def quit_app(request: Request, user: User = Depends(web_user)):
    from cpa_tax import desktop

    if not desktop_mode() or not desktop.request_quit():
        return go("/app", "Quit only applies to the desktop app.")
    return render(request, "quit.html", None, None)


@router.get("/settings/backup")
def settings_backup(user: User = Depends(web_user)):
    from cpa_tax import desktop

    folder = _data_folder()
    if folder is None or not _can_manage_data(user):
        return go("/app/settings", "Backups are made by the business owner in the desktop app.")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / desktop.DB_FILE
        src = sqlite3.connect(folder / desktop.DB_FILE)
        dst = sqlite3.connect(copy)
        with dst:
            src.backup(dst)      # consistent copy even while the app is running
        src.close()
        dst.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(copy, desktop.DB_FILE)
            z.write(folder / desktop.KEY_FILE, desktop.KEY_FILE)
            z.writestr("README.txt", "CPA Tax Platform backup. Keep this file private: it contains your "
                       "payroll data and the key that unlocks SSNs and tax IDs.\n"
                       "To restore: Settings > Restore from backup.\n")
    name = f"cpa-tax-backup-{dt.date.today():%Y-%m-%d}.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/settings/restore")
async def settings_restore(request: Request, user: User = Depends(web_user)):
    from cpa_tax import desktop

    folder = _data_folder()
    if folder is None or not _can_manage_data(user):
        return go("/app/settings", "Restoring is done by the business owner in the desktop app.")
    upload = (await request.form()).get("backup")
    data = await upload.read() if upload is not None and hasattr(upload, "read") else b""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
            if not {desktop.DB_FILE, desktop.KEY_FILE} <= names:
                raise zipfile.BadZipFile
            if not z.read(desktop.DB_FILE).startswith(b"SQLite format 3"):
                raise zipfile.BadZipFile
    except zipfile.BadZipFile:
        return go("/app/settings", "That file is not a CPA Tax Platform backup. Nothing was changed.")
    (folder / desktop.RESTORE_FILE).write_bytes(data)
    return go("/app/settings", "Backup received. Click Quit, then open the app again to finish restoring. "
                               "Your current data is kept in a before-restore folder.")


# ---------- errors ----------

def install(app) -> None:
    from fastapi.staticfiles import StaticFiles

    app.include_router(router)
    app.mount("/app/static", StaticFiles(directory=HERE / "static"), name="web-static")

    @app.exception_handler(LoginRequired)
    def _login(request: Request, _exc):
        return go("/app/login")

    @app.get("/", include_in_schema=False)
    def _root():
        return RedirectResponse("/app", status_code=307)

    @app.get("/app/ssn/{emp_id}", include_in_schema=False)
    def _ssn(emp_id: int, user: User = Depends(web_user), session: Session = Depends(db)):
        """Full SSN, only on explicit request (for W-2 filing); logged to the audit trail."""
        emp = svc.get_employee(session, user, emp_id)
        svc.audit(session, user, "reveal", "employee_ssn", emp.id)
        return Response(decrypt(emp.ssn_encrypted), media_type="text/plain")
