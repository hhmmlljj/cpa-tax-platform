"""Double-entry ledger: chart of accounts, journal posting, reports."""

from __future__ import annotations

import csv
import datetime as dt
import io
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax.db.models import Account, Client, JournalEntry, LedgerLine, PayRun
from cpa_tax.money import ZERO, D, cents

DEFAULT_CHART = [
    ("1000", "Operating cash", "asset"),
    ("1900", "Uncategorized bank transactions", "asset"),
    ("2100", "Net pay payable", "liability"),
    ("2200", "Federal income tax withheld payable", "liability"),
    ("2210", "FICA payable", "liability"),
    ("2220", "FUTA payable", "liability"),
    ("2230", "State unemployment payable", "liability"),
    ("2240", "Other state payroll liabilities", "liability"),
    ("2250", "Employee deductions payable", "liability"),
    ("3000", "Owner's equity", "equity"),
    ("4000", "Revenue", "income"),
    ("6000", "Wages and salaries", "expense"),
    ("6100", "Employer payroll taxes", "expense"),
    ("6900", "Other expenses", "expense"),
]

# Which liability account each tax code is credited to.
TAX_ACCOUNT = {
    "FIT": "2200",
    "SS": "2210", "MEDICARE": "2210", "ADDL_MEDICARE": "2210",
    "FUTA": "2220",
}


def tax_account(code: str) -> str:
    if code in TAX_ACCOUNT:
        return TAX_ACCOUNT[code]
    if code.endswith("_SUI") or code.endswith("_SUI_EE"):
        return "2230"
    return "2240"


class UnbalancedEntry(ValueError):
    pass


def ensure_chart(session: Session, client: Client) -> dict[str, Account]:
    existing = {a.number: a for a in session.scalars(select(Account).where(Account.client_id == client.id))}
    for number, name, type_ in DEFAULT_CHART:
        if number not in existing:
            acct = Account(firm_id=client.firm_id, client_id=client.id, number=number, name=name, type=type_)
            session.add(acct)
            existing[number] = acct
    session.flush()
    return existing


def post_entry(
    session: Session,
    client: Client,
    entry_date: dt.date,
    memo: str,
    lines: list[tuple[str, Decimal, Decimal, str | None]],   # (account number, debit, credit, memo)
    source_type: str = "manual",
    source_id: int | None = None,
) -> JournalEntry:
    lines = [(n, cents(dr), cents(cr), m) for n, dr, cr, m in lines if dr or cr]
    total_dr = sum((dr for _, dr, _, _ in lines), ZERO)
    total_cr = sum((cr for _, _, cr, _ in lines), ZERO)
    if total_dr != total_cr:
        raise UnbalancedEntry(f"debits {total_dr} != credits {total_cr}")
    if not lines:
        raise UnbalancedEntry("entry has no lines")
    accounts = ensure_chart(session, client)
    entry = JournalEntry(
        firm_id=client.firm_id, client_id=client.id, entry_date=entry_date,
        memo=memo, source_type=source_type, source_id=source_id,
    )
    session.add(entry)
    session.flush()
    for number, dr, cr, m in lines:
        if number not in accounts:
            raise KeyError(f"account {number} not in chart")
        session.add(LedgerLine(
            firm_id=client.firm_id, entry_id=entry.id, account_id=accounts[number].id,
            debit=dr, credit=cr, memo=m,
        ))
    session.flush()
    return entry


def post_pay_run(session: Session, client: Client, run: PayRun) -> JournalEntry:
    """Payroll journal: Dr wages and employer taxes; Cr net pay and each liability."""
    gross = employer_tax = net = ZERO
    credits: dict[str, Decimal] = {}
    for stub in run.stubs:
        gross += D(stub.gross)
        net += D(stub.net_pay)
        for line in stub.lines:
            amt = D(line.amount)
            if line.kind == "tax":
                acct = tax_account(line.code)
                credits[acct] = credits.get(acct, ZERO) + amt
                if line.payer == "employer":
                    employer_tax += amt
            elif line.kind == "deduction":
                credits["2250"] = credits.get("2250", ZERO) + amt
    lines = [
        ("6000", gross, ZERO, "Gross wages"),
        ("6100", employer_tax, ZERO, "Employer payroll taxes"),
        ("2100", ZERO, net, "Net pay"),
    ] + [(acct, ZERO, amt, None) for acct, amt in sorted(credits.items())]
    return post_entry(session, client, run.pay_date, f"Payroll {run.pay_date.isoformat()}",
                      lines, source_type="pay_run", source_id=run.id)


@dataclass
class Balance:
    number: str
    name: str
    type: str
    debit: Decimal
    credit: Decimal

    @property
    def net(self) -> Decimal:
        """Natural-sign balance: positive debit for assets/expenses, positive credit otherwise."""
        if self.type in ("asset", "expense"):
            return self.debit - self.credit
        return self.credit - self.debit


def trial_balance(session: Session, client: Client, as_of: dt.date, start: dt.date | None = None) -> list[Balance]:
    q = (
        select(Account, LedgerLine)
        .join(LedgerLine, LedgerLine.account_id == Account.id)
        .join(JournalEntry, JournalEntry.id == LedgerLine.entry_id)
        .where(Account.client_id == client.id, JournalEntry.entry_date <= as_of)
    )
    if start:
        q = q.where(JournalEntry.entry_date >= start)
    out: dict[str, Balance] = {}
    for acct, line in session.execute(q):
        b = out.setdefault(acct.number, Balance(acct.number, acct.name, acct.type, ZERO, ZERO))
        b.debit += D(line.debit)
        b.credit += D(line.credit)
    return sorted(out.values(), key=lambda b: b.number)


def income_statement(session: Session, client: Client, start: dt.date, end: dt.date) -> dict:
    rows = [b for b in trial_balance(session, client, end, start) if b.type in ("income", "expense")]
    income = sum((b.net for b in rows if b.type == "income"), ZERO)
    expense = sum((b.net for b in rows if b.type == "expense"), ZERO)
    return {"rows": rows, "income": income, "expense": expense, "net_income": income - expense}


def balance_sheet(session: Session, client: Client, as_of: dt.date) -> dict:
    rows = trial_balance(session, client, as_of)
    by = lambda t: sum((b.net for b in rows if b.type == t), ZERO)  # noqa: E731
    earnings = by("income") - by("expense")
    return {
        "assets": by("asset"),
        "liabilities": by("liability"),
        "equity": by("equity") + earnings,
        "rows": [b for b in rows if b.type in ("asset", "liability", "equity")],
    }


def import_bank_csv(session: Session, client: Client, text: str) -> list[JournalEntry]:
    """Import a bank CSV with columns date,description,amount (positive = deposit).

    Each row posts against cash and the uncategorized account, to be
    reclassified later. Rows already imported (same date, description and
    amount) are skipped, the duplicate-import bug Bigcapital users hit.
    """
    existing = {
        (e.entry_date, e.memo)
        for e in session.scalars(select(JournalEntry).where(
            JournalEntry.client_id == client.id, JournalEntry.source_type == "bank_import"))
    }
    entries = []
    for row in csv.DictReader(io.StringIO(text)):
        date = dt.date.fromisoformat(row["date"].strip())
        amount = cents(row["amount"].strip())
        memo = f"{row['description'].strip()} [{amount}]"
        if (date, memo) in existing or amount == ZERO:
            continue
        if amount > ZERO:
            lines = [("1000", amount, ZERO, None), ("1900", ZERO, amount, None)]
        else:
            lines = [("1900", -amount, ZERO, None), ("1000", ZERO, -amount, None)]
        entries.append(post_entry(session, client, date, memo, lines, source_type="bank_import"))
        existing.add((date, memo))
    return entries
