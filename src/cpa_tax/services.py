"""Application services: the only place that touches both the database and
the calculation modules. Every function takes the acting user and scopes
reads and writes to that user's firm (and client, for client contacts)."""

from __future__ import annotations

import datetime as dt
import secrets
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax.db.models import (
    AuditLog,
    Client,
    ClientStateAccount,
    Deadline,
    Employee,
    Firm,
    PayRun,
    PayStub,
    PayStubLine,
    User,
    WithholdingCertificate,
)
from cpa_tax.deadlines import calendar
from cpa_tax.ledger import service as ledger
from cpa_tax.money import ZERO, D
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
from cpa_tax.payroll.engine import SUPPORTED_STATES
from cpa_tax.security.crypto import encrypt, hash_token, last4


class NotFound(LookupError):
    pass


class Forbidden(PermissionError):
    pass


class InvalidRequest(ValueError):
    pass


def audit(session: Session, user: User | None, action: str, entity: str, entity_id: int | None, **detail) -> None:
    session.add(AuditLog(
        firm_id=user.firm_id if user else detail.pop("firm_id"),
        user_id=user.id if user else None,
        action=action, entity=entity, entity_id=entity_id,
        detail={k: str(v) for k, v in detail.items()},
    ))


# ---------- firms and users ----------

def create_firm_with_admin(session: Session, firm_name: str, email: str, name: str) -> tuple[Firm, User, str]:
    firm = Firm(name=firm_name)
    session.add(firm)
    session.flush()
    user, token = create_user(session, None, email, name, "cpa_admin", firm_id=firm.id)
    return firm, user, token


def create_user(session: Session, actor: User | None, email: str, name: str, role: str,
                client_id: int | None = None, firm_id: int | None = None) -> tuple[User, str]:
    if actor is not None:
        require_role(actor, "cpa_admin")
        firm_id = actor.firm_id
        if client_id is not None:
            get_client(session, actor, client_id)
    if role not in ("cpa_admin", "cpa_staff", "client_contact"):
        raise InvalidRequest(f"unknown role {role}")
    if role == "client_contact" and client_id is None:
        raise InvalidRequest("client_contact needs a client_id")
    token = secrets.token_urlsafe(32)
    user = User(firm_id=firm_id, email=email, name=name, role=role, client_id=client_id,
                api_token_hash=hash_token(token))
    session.add(user)
    session.flush()
    audit(session, actor, "create", "user", user.id, firm_id=firm_id, email=email, role=role)
    return user, token


def user_for_token(session: Session, token: str) -> User | None:
    return session.scalar(select(User).where(User.api_token_hash == hash_token(token)))


def require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise Forbidden(f"role {user.role} cannot do this")


# ---------- clients ----------

def create_client(session: Session, user: User, legal_name: str, ein: str, home_state: str,
                  deposit_schedule: str = "monthly", state_accounts: list[dict] | None = None) -> Client:
    require_role(user, "cpa_admin", "cpa_staff")
    if deposit_schedule not in ("monthly", "semiweekly"):
        raise InvalidRequest("deposit_schedule must be monthly or semiweekly")
    client = Client(firm_id=user.firm_id, legal_name=legal_name, ein_encrypted=encrypt(ein),
                    ein_last4=last4(ein), home_state=home_state.upper(), deposit_schedule=deposit_schedule)
    session.add(client)
    session.flush()
    for sa in state_accounts or []:
        upsert_state_account(session, user, client.id, **sa)
    ledger.ensure_chart(session, client)
    audit(session, user, "create", "client", client.id, legal_name=legal_name)
    return client


def list_clients(session: Session, user: User) -> list[Client]:
    q = select(Client).where(Client.firm_id == user.firm_id)
    if user.role == "client_contact":
        q = q.where(Client.id == user.client_id)
    return list(session.scalars(q.order_by(Client.legal_name)))


def get_client(session: Session, user: User, client_id: int) -> Client:
    client = session.get(Client, client_id)
    if client is None or client.firm_id != user.firm_id:
        raise NotFound("client not found")
    if user.role == "client_contact" and user.client_id != client_id:
        raise NotFound("client not found")
    return client


def upsert_state_account(session: Session, user: User, client_id: int, state: str, **fields) -> ClientStateAccount:
    require_role(user, "cpa_admin", "cpa_staff")
    client = get_client(session, user, client_id)
    state = state.upper()
    sa = session.scalar(select(ClientStateAccount).where(
        ClientStateAccount.client_id == client.id, ClientStateAccount.state == state))
    if sa is None:
        sa = ClientStateAccount(firm_id=client.firm_id, client_id=client.id, state=state)
        session.add(sa)
    for k, v in fields.items():
        setattr(sa, k, D(v) if k in ("sui_rate", "lni_employer_hourly", "lni_employee_hourly") and v is not None else v)
    session.flush()
    audit(session, user, "upsert", "client_state_account", sa.id, state=state)
    return sa


# ---------- employees and W-4 ----------

def create_employee(session: Session, user: User, client_id: int, *, first_name: str, last_name: str,
                    ssn: str, work_state: str, resident_state: str | None = None, pay_type: str,
                    pay_rate: Decimal, pay_frequency: str, hire_date: dt.date,
                    address: dict | None = None, exemptions: list[str] | None = None,
                    w4: dict | None = None) -> Employee:
    require_role(user, "cpa_admin", "cpa_staff")
    client = get_client(session, user, client_id)
    work_state = work_state.upper()
    if work_state not in SUPPORTED_STATES:
        raise InvalidRequest(f"work state {work_state} is not supported yet")
    if pay_type not in ("salary", "hourly"):
        raise InvalidRequest("pay_type must be salary or hourly")
    PayFrequency(pay_frequency)
    emp = Employee(
        firm_id=client.firm_id, client_id=client.id, first_name=first_name, last_name=last_name,
        ssn_encrypted=encrypt(ssn), ssn_last4=last4(ssn), work_state=work_state,
        resident_state=(resident_state or work_state).upper(), pay_type=pay_type, pay_rate=D(pay_rate),
        pay_frequency=pay_frequency, hire_date=hire_date, address=address or {}, exemptions=exemptions or [],
    )
    session.add(emp)
    session.flush()
    add_w4(session, user, emp.id, hire_date, w4 or {})
    session.add(Deadline(
        firm_id=client.firm_id, client_id=client.id, kind="NEW_HIRE", jurisdiction=work_state,
        period_label=f"employee-{emp.id}", due_date=calendar.new_hire_report_due(hire_date),
        description=f"New hire report for {first_name} {last_name} ({work_state})",
    ))
    audit(session, user, "create", "employee", emp.id, client_id=client.id)
    return emp


def get_employee(session: Session, user: User, employee_id: int) -> Employee:
    emp = session.get(Employee, employee_id)
    if emp is None or emp.firm_id != user.firm_id:
        raise NotFound("employee not found")
    get_client(session, user, emp.client_id)
    return emp


def list_employees(session: Session, user: User, client_id: int) -> list[Employee]:
    get_client(session, user, client_id)
    return list(session.scalars(select(Employee).where(Employee.client_id == client_id).order_by(Employee.last_name)))


W4_FIELDS = {"filing_status", "form_version", "step2_checkbox", "dependents_credit", "other_income",
             "deductions", "extra_withholding", "allowances", "exempt"}


def add_w4(session: Session, user: User, employee_id: int, effective_from: dt.date, data: dict) -> WithholdingCertificate:
    """Store a new federal W-4 version; earlier versions stay for recalculation."""
    emp = get_employee(session, user, employee_id)
    unknown = set(data) - W4_FIELDS
    if unknown:
        raise InvalidRequest(f"unknown W-4 fields {sorted(unknown)}")
    w4_from_data(data)   # validate
    cert = WithholdingCertificate(firm_id=emp.firm_id, employee_id=emp.id, jurisdiction="US", form="W-4",
                                  effective_from=effective_from, data={k: str(v) for k, v in data.items()})
    session.add(cert)
    session.flush()
    audit(session, user, "create", "w4", cert.id, employee_id=emp.id, effective_from=effective_from)
    return cert


def w4_from_data(data: dict) -> FederalW4:
    def b(v):
        return str(v).lower() in ("true", "1", "yes")
    return FederalW4(
        filing_status=FilingStatus(data.get("filing_status", "single")),
        form_version=str(data.get("form_version", "2020")),
        step2_checkbox=b(data.get("step2_checkbox", False)),
        dependents_credit=D(data.get("dependents_credit", "0")),
        other_income=D(data.get("other_income", "0")),
        deductions=D(data.get("deductions", "0")),
        extra_withholding=D(data.get("extra_withholding", "0")),
        allowances=int(data.get("allowances", 0)),
        exempt=b(data.get("exempt", False)),
    )


def w4_on(emp: Employee, on: dt.date, jurisdiction: str = "US") -> WithholdingCertificate | None:
    certs = [c for c in emp.certificates if c.jurisdiction == jurisdiction and c.effective_from <= on]
    return max(certs, key=lambda c: (c.effective_from, c.id)) if certs else None


# ---------- payroll ----------

def ytd_wages(session: Session, employee_id: int, pay_date: dt.date) -> dict[str, Decimal]:
    """Taxable wages already counted toward each wage base this calendar year
    (approved runs only, pay dates before this one)."""
    q = (
        select(PayStubLine)
        .join(PayStub, PayStub.id == PayStubLine.stub_id)
        .join(PayRun, PayRun.id == PayStub.pay_run_id)
        .where(PayStub.employee_id == employee_id, PayRun.status == "approved",
               PayStub.pay_date >= dt.date(pay_date.year, 1, 1), PayStub.pay_date < pay_date,
               PayStubLine.kind == "tax")
    )
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    seen: set[tuple[int, str]] = set()
    for line in session.scalars(q):
        if (line.stub_id, line.code) in seen:   # employee and employer lines share one wage base
            continue
        seen.add((line.stub_id, line.code))
        out[line.code] += D(line.taxable_wages or 0)
        if line.code == "FIT":
            out["FIT_SUPPLEMENTAL"] += D(line.meta.get("supplemental_wages", "0"))
    return dict(out)


def _employer_context(client: Client, state: str) -> EmployerContext:
    sa = next((s for s in client.state_accounts if s.state == state), None)
    if sa is None:
        return EmployerContext(work_state=state)
    return EmployerContext(
        work_state=state, sui_rate=sa.sui_rate, state_employee_count=sa.employee_count,
        pfml_employer_opt_in=sa.pfml_employer_opt_in,
        lni_employer_hourly=sa.lni_employer_hourly, lni_employee_hourly=sa.lni_employee_hourly,
    )


def create_pay_run(session: Session, user: User, client_id: int, period_start: dt.date, period_end: dt.date,
                   pay_date: dt.date, items: list[dict] | None = None) -> PayRun:
    """Draft a pay run for every active employee of the client.

    ``items`` optionally overrides per employee: {"employee_id", "hours",
    "overtime_hours", "bonus", "deductions": [{"code", "amount", "kind"}]}.
    Salaried employees default to pay_rate per period; hourly employees need hours.
    """
    require_role(user, "cpa_admin", "cpa_staff")
    client = get_client(session, user, client_id)
    overrides = {int(i["employee_id"]): i for i in items or []}
    run = PayRun(firm_id=client.firm_id, client_id=client.id, period_start=period_start,
                 period_end=period_end, pay_date=pay_date)
    session.add(run)
    session.flush()
    employees = [e for e in list_employees(session, user, client.id)
                 if e.hire_date <= period_end and (e.termination_date is None or e.termination_date >= period_start)]
    unknown = set(overrides) - {e.id for e in employees}
    if unknown:
        raise InvalidRequest(f"employees {sorted(unknown)} are not active in this client for the period")
    for emp in employees:
        _create_stub(session, client, run, emp, overrides.get(emp.id, {}))
    audit(session, user, "create", "pay_run", run.id, client_id=client.id, pay_date=pay_date)
    return run


def _create_stub(session: Session, client: Client, run: PayRun, emp: Employee, o: dict) -> PayStub:
    earnings = []
    if emp.pay_type == "salary":
        earnings.append(Earning("regular", D(emp.pay_rate), D(o.get("hours", "0"))))
    else:
        hours = D(o.get("hours", "0"))
        earnings.append(Earning("regular", D(emp.pay_rate) * hours, hours))
        if D(o.get("overtime_hours", "0")):
            ot = D(o["overtime_hours"])
            earnings.append(Earning("overtime", D(emp.pay_rate) * ot * D("1.5"), ot))
    if D(o.get("bonus", "0")):
        earnings.append(Earning("bonus", D(o["bonus"]), supplemental=True))
    deductions = [Deduction(d["code"], D(d["amount"]), DeductionKind(d["kind"])) for d in o.get("deductions", [])]

    cert = w4_on(emp, run.pay_date)
    if cert is None:
        raise InvalidRequest(f"employee {emp.id} has no W-4 effective on {run.pay_date}")
    w4 = w4_from_data(cert.data)
    inp = PaycheckInput(
        pay_date=run.pay_date, frequency=PayFrequency(emp.pay_frequency), earnings=earnings, w4=w4,
        employer=_employer_context(client, emp.work_state), deductions=deductions,
        ytd_wages=ytd_wages(session, emp.id, run.pay_date), exemptions=frozenset(emp.exemptions or []),
    )
    pc = calculate_paycheck(inp)
    stub = PayStub(
        firm_id=client.firm_id, pay_run_id=run.id, employee_id=emp.id, pay_date=run.pay_date,
        gross=pc.gross, fit_wages=pc.fit_wages, fica_wages=pc.fica_wages, net_pay=pc.net_pay,
        warnings=pc.warnings,
        inputs={"work_state": emp.work_state, "frequency": emp.pay_frequency, "w4_certificate_id": cert.id,
                "w4": cert.data, "ytd_wages": {k: str(v) for k, v in inp.ytd_wages.items()}},
    )
    session.add(stub)
    session.flush()
    supplemental = sum((e.amount for e in earnings if e.supplemental), ZERO)
    for e in pc.earnings:
        session.add(PayStubLine(firm_id=client.firm_id, stub_id=stub.id, kind="earning", code=e.code,
                                hours=e.hours, amount=e.amount, meta={"supplemental": e.supplemental}))
    for d in pc.deductions:
        session.add(PayStubLine(firm_id=client.firm_id, stub_id=stub.id, kind="deduction", code=d.code,
                                payer="employee", amount=d.amount, meta={"kind": d.kind.value}))
    for t in pc.taxes:
        meta = {"name": t.name, "citations": list(t.citations)}
        if t.code == "FIT":
            meta["supplemental_wages"] = str(min(supplemental, pc.fit_wages))
        session.add(PayStubLine(firm_id=client.firm_id, stub_id=stub.id, kind="tax", code=t.code, payer=t.payer,
                                taxable_wages=t.taxable_wages, amount=t.amount, rule_ref=t.rule_ref, meta=meta))
    session.flush()
    return stub


def get_pay_run(session: Session, user: User, run_id: int) -> PayRun:
    run = session.get(PayRun, run_id)
    if run is None or run.firm_id != user.firm_id:
        raise NotFound("pay run not found")
    get_client(session, user, run.client_id)
    return run


def approve_pay_run(session: Session, user: User, run_id: int) -> PayRun:
    """Lock the run, post the payroll journal entry and add its deposit deadline."""
    require_role(user, "cpa_admin", "cpa_staff")
    run = get_pay_run(session, user, run_id)
    if run.status != "draft":
        raise InvalidRequest("pay run is already approved")
    client = get_client(session, user, run.client_id)
    run.status = "approved"
    entry = ledger.post_pay_run(session, client, run)
    run.journal_entry_id = entry.id
    for due in calendar.federal_deposits([run.pay_date], client.deposit_schedule):
        _upsert_deadline(session, client, due)
    audit(session, user, "approve", "pay_run", run.id, journal_entry_id=entry.id)
    session.flush()
    return run


# ---------- deadlines ----------

def _upsert_deadline(session: Session, client: Client, due: calendar.Due) -> Deadline:
    d = session.scalar(select(Deadline).where(
        Deadline.client_id == client.id, Deadline.kind == due.kind,
        Deadline.jurisdiction == due.jurisdiction, Deadline.period_label == due.period_label))
    if d is None:
        d = Deadline(firm_id=client.firm_id, client_id=client.id, kind=due.kind, jurisdiction=due.jurisdiction,
                     period_label=due.period_label, due_date=due.due_date, description=due.description)
        session.add(d)
    else:
        d.due_date, d.description = due.due_date, due.description
    return d


def generate_deadlines(session: Session, user: User, client_id: int, year: int) -> list[Deadline]:
    """Federal filings for the year plus quarterly reports for every state
    the client has employees or a state account in."""
    client = get_client(session, user, client_id)
    states = {e.work_state for e in list_employees(session, user, client.id)} | {s.state for s in client.state_accounts}
    dues = calendar.federal_filings(year)
    for st in sorted(states):
        dues += calendar.state_filings(st, year)
    out = [_upsert_deadline(session, client, d) for d in dues]
    session.flush()
    return out


def list_deadlines(session: Session, user: User, start: dt.date, end: dt.date, client_id: int | None = None) -> list[Deadline]:
    """The CPA workbench view: every client's deadlines in a date window."""
    q = select(Deadline).where(Deadline.firm_id == user.firm_id, Deadline.due_date >= start, Deadline.due_date <= end)
    if client_id is not None:
        get_client(session, user, client_id)
        q = q.where(Deadline.client_id == client_id)
    elif user.role == "client_contact":
        q = q.where(Deadline.client_id == user.client_id)
    return list(session.scalars(q.order_by(Deadline.due_date, Deadline.client_id)))
