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
    ApiToken,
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
from cpa_tax.money import ZERO, D, cents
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
from cpa_tax.security.crypto import encrypt, hash_password, hash_token, last4, verify_password

# Roles. CPA-firm users see every client of their firm; the other roles are
# tied to one client (``User.client_id``).
WRITE_ROLES = ("cpa_admin", "cpa_staff", "business_owner", "accountant")
ADMIN_ROLES = ("cpa_admin", "business_owner")
CLIENT_SCOPED_ROLES = ("client_contact", "business_owner", "accountant")
ALL_ROLES = ("cpa_admin", "cpa_staff", "client_contact", "business_owner", "accountant")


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


ENTITY_TYPES = ("sole_prop", "single_member_llc", "partnership", "s_corp", "c_corp")
EMPLOYMENT_TYPES = ("full_time", "part_time", "seasonal", "temporary")


def signup_business(session: Session, *, business_name: str, owner_name: str, email: str, password: str,
                    state: str, entity_type: str = "single_member_llc", ein: str | None = None,
                    deposit_schedule: str = "monthly") -> tuple[Firm, Client, User, str]:
    """A small business signs up on its own: it becomes its own tenant with one
    client (itself) and an owner who can do everything for that business."""
    if len(password) < 8:
        raise InvalidRequest("password must be at least 8 characters")
    if entity_type not in ENTITY_TYPES:
        raise InvalidRequest(f"entity_type must be one of {ENTITY_TYPES}")
    state = state.upper()
    if state not in SUPPORTED_STATES:
        raise InvalidRequest(f"{state} is not supported yet; supported states are {sorted(SUPPORTED_STATES)}")
    firm = Firm(name=business_name, kind="business")
    session.add(firm)
    session.flush()
    client = Client(firm_id=firm.id, legal_name=business_name, home_state=state, entity_type=entity_type,
                    deposit_schedule=deposit_schedule,
                    ein_encrypted=encrypt(ein) if ein else None, ein_last4=last4(ein) if ein else None)
    session.add(client)
    session.flush()
    session.add(ClientStateAccount(firm_id=firm.id, client_id=client.id, state=state))
    ledger.ensure_chart(session, client)
    user, token = create_user(session, None, email, owner_name, "business_owner", client_id=client.id, firm_id=firm.id)
    user.password_hash = hash_password(password)
    audit(session, user, "signup", "client", client.id, entity_type=entity_type)
    session.flush()
    session.refresh(client)
    return firm, client, user, token


def authenticate(session: Session, email: str, password: str) -> User | None:
    user = session.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or not verify_password(password, user.password_hash):
        return None
    return user


def set_password(session: Session, user: User, password: str) -> None:
    if len(password) < 8:
        raise InvalidRequest("password must be at least 8 characters")
    user.password_hash = hash_password(password)


def create_user(session: Session, actor: User | None, email: str, name: str, role: str,
                client_id: int | None = None, firm_id: int | None = None) -> tuple[User, str]:
    if actor is not None:
        require_role(actor, *ADMIN_ROLES)
        firm_id = actor.firm_id
        if actor.role == "business_owner":
            # A business can add its own staff, an outside accountant or another owner, all tied to the business.
            if role not in CLIENT_SCOPED_ROLES:
                raise Forbidden("a business can invite business_owner, accountant or client_contact users")
            client_id = actor.client_id
        if client_id is not None:
            get_client(session, actor, client_id)
    if role not in ALL_ROLES:
        raise InvalidRequest(f"unknown role {role}")
    if role in CLIENT_SCOPED_ROLES and client_id is None:
        raise InvalidRequest(f"{role} needs a client_id")
    if session.scalar(select(User).where(User.email == email.strip().lower())) is not None:
        raise InvalidRequest("this email already has an account")
    token = secrets.token_urlsafe(32)
    email = email.strip().lower()
    user = User(firm_id=firm_id, email=email, name=name, role=role, client_id=client_id)
    session.add(user)
    session.flush()
    session.add(ApiToken(user_id=user.id, token_hash=hash_token(token), kind="api"))
    audit(session, actor, "create", "user", user.id, firm_id=firm_id, email=email, role=role)
    return user, token


def user_for_token(session: Session, token: str) -> User | None:
    return session.scalar(select(User).join(ApiToken, ApiToken.user_id == User.id)
                          .where(ApiToken.token_hash == hash_token(token)))


def issue_token(session: Session, user: User, kind: str = "session") -> str:
    token = secrets.token_urlsafe(32)
    session.add(ApiToken(user_id=user.id, token_hash=hash_token(token), kind=kind))
    session.flush()
    return token


def revoke_token(session: Session, token: str) -> None:
    t = session.scalar(select(ApiToken).where(ApiToken.token_hash == hash_token(token)))
    if t is not None:
        session.delete(t)


def require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise Forbidden(f"role {user.role} cannot do this")


# ---------- clients ----------

def create_client(session: Session, user: User, legal_name: str, ein: str | None, home_state: str,
                  deposit_schedule: str = "monthly", state_accounts: list[dict] | None = None,
                  entity_type: str = "single_member_llc") -> Client:
    require_role(user, "cpa_admin", "cpa_staff")
    if entity_type not in ENTITY_TYPES:
        raise InvalidRequest(f"entity_type must be one of {ENTITY_TYPES}")
    if deposit_schedule not in ("monthly", "semiweekly"):
        raise InvalidRequest("deposit_schedule must be monthly or semiweekly")
    client = Client(firm_id=user.firm_id, legal_name=legal_name, ein_encrypted=encrypt(ein) if ein else None,
                    ein_last4=last4(ein) if ein else None, home_state=home_state.upper(),
                    deposit_schedule=deposit_schedule, entity_type=entity_type)
    session.add(client)
    session.flush()
    for sa in state_accounts or []:
        upsert_state_account(session, user, client.id, **sa)
    ledger.ensure_chart(session, client)
    audit(session, user, "create", "client", client.id, legal_name=legal_name)
    return client


def list_clients(session: Session, user: User) -> list[Client]:
    q = select(Client).where(Client.firm_id == user.firm_id)
    if user.role in CLIENT_SCOPED_ROLES:
        q = q.where(Client.id == user.client_id)
    return list(session.scalars(q.order_by(Client.legal_name)))


def get_client(session: Session, user: User, client_id: int) -> Client:
    client = session.get(Client, client_id)
    if client is None or client.firm_id != user.firm_id:
        raise NotFound("client not found")
    if user.role in CLIENT_SCOPED_ROLES and user.client_id != client_id:
        raise NotFound("client not found")
    return client


CLIENT_EDITABLE = {"legal_name", "ein", "deposit_schedule", "entity_type", "address", "fiscal_year_end_month"}


def update_client(session: Session, user: User, client_id: int, **changes) -> Client:
    require_role(user, *WRITE_ROLES)
    client = get_client(session, user, client_id)
    unknown = set(changes) - CLIENT_EDITABLE
    if unknown:
        raise InvalidRequest(f"cannot edit {sorted(unknown)}")
    if "entity_type" in changes and changes["entity_type"] not in ENTITY_TYPES:
        raise InvalidRequest(f"entity_type must be one of {ENTITY_TYPES}")
    if "deposit_schedule" in changes and changes["deposit_schedule"] not in ("monthly", "semiweekly"):
        raise InvalidRequest("deposit_schedule must be monthly or semiweekly")
    if changes.get("ein"):
        ein = changes.pop("ein")
        if len("".join(ch for ch in ein if ch.isdigit())) != 9:
            raise InvalidRequest("EIN must have 9 digits")
        client.ein_encrypted, client.ein_last4 = encrypt(ein), last4(ein)
    changes.pop("ein", None)
    for k, v in changes.items():
        setattr(client, k, v)
    session.flush()
    audit(session, user, "update", "client", client.id, fields=sorted(changes))
    return client


def upsert_state_account(session: Session, user: User, client_id: int, state: str, **fields) -> ClientStateAccount:
    require_role(user, *WRITE_ROLES)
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
                    w4: dict | None = None, employment_type: str = "full_time",
                    job_title: str | None = None, email: str | None = None) -> Employee:
    require_role(user, *WRITE_ROLES)
    client = get_client(session, user, client_id)
    work_state = work_state.upper()
    _validate_employee_fields(work_state, pay_type, pay_frequency, employment_type, D(pay_rate))
    if len("".join(ch for ch in ssn if ch.isdigit())) != 9:
        raise InvalidRequest("SSN must have 9 digits")
    emp = Employee(
        firm_id=client.firm_id, client_id=client.id, first_name=first_name, last_name=last_name,
        ssn_encrypted=encrypt(ssn), ssn_last4=last4(ssn), work_state=work_state,
        resident_state=(resident_state or work_state).upper(), pay_type=pay_type, pay_rate=cents(pay_rate),
        pay_frequency=pay_frequency, hire_date=hire_date, address=address or {}, exemptions=exemptions or [],
        employment_type=employment_type, job_title=job_title, email=email,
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


def _validate_employee_fields(work_state: str, pay_type: str, pay_frequency: str, employment_type: str,
                              pay_rate: Decimal) -> None:
    if work_state not in SUPPORTED_STATES:
        raise InvalidRequest(f"work state {work_state} is not supported yet")
    if pay_type not in ("salary", "hourly"):
        raise InvalidRequest("pay_type must be salary or hourly")
    if employment_type not in EMPLOYMENT_TYPES:
        raise InvalidRequest(f"employment_type must be one of {EMPLOYMENT_TYPES}")
    if pay_rate <= 0:
        raise InvalidRequest("pay rate must be more than 0")
    try:
        PayFrequency(pay_frequency)
    except ValueError:
        raise InvalidRequest(f"unknown pay frequency {pay_frequency}") from None


EMPLOYEE_EDITABLE = {"first_name", "last_name", "job_title", "email", "address", "employment_type", "pay_type",
                     "pay_rate", "pay_frequency", "work_state", "resident_state", "termination_date", "exemptions"}


def update_employee(session: Session, user: User, employee_id: int, **changes) -> Employee:
    """Edit an employee. Changes apply to pay runs created afterwards; past
    stubs keep what they were calculated with. W-4 changes go through add_w4."""
    require_role(user, *WRITE_ROLES)
    emp = get_employee(session, user, employee_id)
    unknown = set(changes) - EMPLOYEE_EDITABLE
    if unknown:
        raise InvalidRequest(f"cannot edit {sorted(unknown)}")
    for k in ("work_state", "resident_state"):
        if changes.get(k):
            changes[k] = changes[k].upper()
    merged = {k: changes.get(k, getattr(emp, k)) for k in ("work_state", "pay_type", "pay_frequency", "employment_type", "pay_rate")}
    _validate_employee_fields(merged["work_state"], merged["pay_type"], merged["pay_frequency"],
                              merged["employment_type"], D(merged["pay_rate"]))
    for k, v in changes.items():
        setattr(emp, k, cents(v) if k == "pay_rate" else v)
    session.flush()
    audit(session, user, "update", "employee", emp.id, fields=sorted(changes))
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
    require_role(user, *WRITE_ROLES)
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
    require_role(user, *WRITE_ROLES)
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
    dues += calendar.business_filings(client.entity_type, year, client.fiscal_year_end_month)
    from cpa_tax.db.models import Contractor, ContractorPayment  # local: contractors are optional
    if session.scalar(select(Contractor.id).where(Contractor.client_id == client.id).limit(1)) is not None:
        has_backup = session.scalar(select(ContractorPayment.id).where(
            ContractorPayment.client_id == client.id, ContractorPayment.backup_withholding > 0).limit(1)) is not None
        dues += calendar.information_returns(year, backup_withholding=has_backup)
    out = [_upsert_deadline(session, client, d) for d in dues]
    session.flush()
    return out


def list_deadlines(session: Session, user: User, start: dt.date, end: dt.date, client_id: int | None = None) -> list[Deadline]:
    """The CPA workbench view: every client's deadlines in a date window."""
    q = select(Deadline).where(Deadline.firm_id == user.firm_id, Deadline.due_date >= start, Deadline.due_date <= end)
    if client_id is not None:
        get_client(session, user, client_id)
        q = q.where(Deadline.client_id == client_id)
    elif user.role in CLIENT_SCOPED_ROLES:
        q = q.where(Deadline.client_id == user.client_id)
    return list(session.scalars(q.order_by(Deadline.due_date, Deadline.client_id)))


# ---------- owner's personal taxes ----------

OWNER_TAX_FIELDS = {"filing_status", "prior_year_tax", "prior_year_agi", "other_w2_wages", "ownership_pct"}


def update_owner_tax_profile(session: Session, user: User, client_id: int, **fields) -> Client:
    require_role(user, *WRITE_ROLES)
    client = get_client(session, user, client_id)
    unknown = set(fields) - OWNER_TAX_FIELDS - {"payments"}
    if unknown:
        raise InvalidRequest(f"unknown owner tax fields {sorted(unknown)}")
    if "filing_status" in fields and fields["filing_status"] not in ("single", "mfj", "mfs", "hoh"):
        raise InvalidRequest("filing_status must be single, mfj, mfs or hoh")
    client.owner_tax = {**(client.owner_tax or {}), **{k: str(v) for k, v in fields.items() if k != "payments"}}
    if "payments" in fields:
        client.owner_tax = {**client.owner_tax, "payments": {k: [str(x) for x in v] for k, v in fields["payments"].items()}}
    session.flush()
    audit(session, user, "update", "owner_tax", client.id)
    return client


def owner_tax_overview(session: Session, user: User, client_id: int, year: int, as_of: dt.date | None = None) -> dict:
    """Profit so far, the owner's SE tax on it, and the 1040-ES installment plan."""
    from cpa_tax import owner_tax

    client = get_client(session, user, client_id)
    as_of = min(as_of or dt.date.today(), dt.date(year, 12, 31))
    pl = ledger.income_statement(session, client, dt.date(year, 1, 1), as_of)
    profile = client.owner_tax or {}
    share = D(profile.get("ownership_pct", "100")) / 100
    profit = pl["net_income"] * share
    months = max(as_of.month - (0 if as_of.day >= 28 else 1), 1)
    projected = profit * 12 / months if as_of < dt.date(year, 12, 31) else profit
    status = profile.get("filing_status", "single")
    applies = client.entity_type in owner_tax.SE_ENTITIES
    se = owner_tax.self_employment_tax(projected, year, D(profile.get("other_w2_wages", "0")), status) if applies else None
    plan = None
    if "prior_year_tax" in profile:
        plan = owner_tax.safe_harbor_plan(
            year, D(profile["prior_year_tax"]), D(profile.get("prior_year_agi", "0")), status,
            paid=[D(x) for x in (profile.get("payments", {}) or {}).get(str(year), [])])
    return {
        "year": year, "as_of": as_of, "entity_type": client.entity_type, "se_tax_applies": applies,
        "profit_to_date": cents(profit), "projected_profit": cents(projected),
        "self_employment_tax": se, "estimated_tax_plan": plan, "profile": profile,
    }


def todo(session: Session, user: User, client_id: int, today: dt.date, days: int = 45) -> dict:
    """What the business needs to do next, in plain language: upcoming
    deadlines plus information that is missing and would change the numbers."""
    from cpa_tax import contractors
    from cpa_tax.deadlines.help import explain

    client = get_client(session, user, client_id)
    upcoming = []
    for d in list_deadlines(session, user, today, today + dt.timedelta(days=days), client.id):
        if d.status != "open":
            continue
        title, plain = explain(d.kind, d.period_label, d.jurisdiction)
        upcoming.append({"id": d.id, "due_date": d.due_date, "kind": d.kind, "title": title, "plain": plain,
                         "description": d.description, "days_left": (d.due_date - today).days})
    missing = []
    if not client.ein_last4 and list_employees(session, user, client.id):
        missing.append({"key": "ein", "text": "Your EIN is missing. Any business with employees needs one; it goes on every 941 and W-2."})
    for sa in client.state_accounts:
        if sa.sui_rate is None:
            missing.append({"key": f"sui_rate_{sa.state}",
                            "text": f"Your {sa.state} unemployment insurance rate is missing, so the new-employer default rate is used. Enter it when the state sends your rate notice."})
    for row in contractors.contractor_summary(session, user, client.id, today.year):
        if row["missing_w9"] or (not row["w9_on_file"] and row["reportable"] > 0 and row["entity_type"] != "corporation"):
            missing.append({"key": f"w9_{row['contractor_id']}",
                            "text": f"Contractor {row['name']} hasn't given you a W-9. You've paid ${row['paid_total']:,} this year; without a tax ID, 24% must be withheld from future payments."})
    if client.entity_type in ("sole_prop", "single_member_llc", "partnership") and "prior_year_tax" not in (client.owner_tax or {}):
        missing.append({"key": "owner_tax", "text": "Enter last year's personal tax so we can work out your quarterly estimated payments."})
    return {"client_id": client.id, "today": today, "upcoming": upcoming, "missing": missing}


def delete_draft_pay_run(session: Session, user: User, run_id: int) -> None:
    require_role(user, *WRITE_ROLES)
    run = get_pay_run(session, user, run_id)
    if run.status != "draft":
        raise InvalidRequest("an approved pay run cannot be deleted")
    for stub in run.stubs:
        for line in stub.lines:
            session.delete(line)
        session.delete(stub)
    session.delete(run)
    audit(session, user, "delete", "pay_run", run_id)
    session.flush()


def set_deadline_status(session: Session, user: User, deadline_id: int, status: str) -> Deadline:
    require_role(user, *WRITE_ROLES)
    d = session.get(Deadline, deadline_id)
    if d is None or d.firm_id != user.firm_id:
        raise NotFound("deadline not found")
    get_client(session, user, d.client_id)
    if status not in ("open", "done"):
        raise InvalidRequest("status must be open or done")
    d.status = status
    audit(session, user, "status", "deadline", d.id, status=status)
    session.flush()
    return d


def reset_password_token(session: Session, user: User) -> str:
    """Set a one-off temporary password for an invited user and return it."""
    temp = secrets.token_urlsafe(9)
    user.password_hash = hash_password(temp)
    session.flush()
    return temp
