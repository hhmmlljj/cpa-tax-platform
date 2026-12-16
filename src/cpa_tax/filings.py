"""Filing packages: everything a business needs for one deadline.

For each deadline on the tax page this builds the numbers (from approved pay
stubs, contractor payments and the ledger), how to submit or pay it, and a
downloadable CSV and PDF. Labels use the official form line numbers so the
figures can be copied straight onto the IRS or state form.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy.orm import Session

from cpa_tax import contractors as con
from cpa_tax import services as svc
from cpa_tax.db.models import Client, Deadline, User
from cpa_tax.deadlines.help import explain
from cpa_tax.forms import service as forms
from cpa_tax.ledger import service as ledger
from cpa_tax.money import ZERO, D, cents

# ---------- how to pay or file ----------

METHODS = {
    "eftps": ("EFTPS", "Free. Treasury's electronic tax payment system. Enroll first (a PIN is mailed to you); schedule payments by 8 p.m. ET at least one business day before the due date.",
              "https://www.eftps.gov"),
    "direct_pay": ("IRS Direct Pay (business)", "Free, no enrollment, paid straight from the business bank account. Choose Federal Tax Deposit; works for 941, 940 and 945. Up to 5 payments per 24 hours.",
                   "https://directpay.irs.gov/directpay/businesspayment?lang=en"),
    "bta": ("IRS Business Tax Account", "Sign in to the business's IRS account to pay and see payment history and balances.",
            "https://www.irs.gov/businesses/business-tax-account"),
    "wire": ("Same-day wire", "The fallback if you missed the EFTPS cutoff. Arrange it with your bank in advance; the bank may charge a fee.",
             "https://www.irs.gov/payments/pay-taxes-by-same-day-wire"),
    "direct_pay_individual": ("IRS Direct Pay (individual)", "Free, from your personal bank account. Reason: Estimated Tax; form: 1040-ES.",
                              "https://www.irs.gov/payments/direct-pay-with-bank-account"),
    "irs_online_account": ("IRS Online Account", "Sign in to pay and see the estimated tax you've already paid.", "https://www.irs.gov/payments/your-online-account"),
    "efile_94x": ("E-file (IRS-approved software or tax professional)", "The IRS has no free portal for businesses to upload 941/940/945 directly; they go through IRS-approved software or an authorized e-file provider, which may charge a fee.",
                  "https://www.irs.gov/businesses/e-file-employment-tax-forms"),
    "mail_94x": ("Mail a paper form", "Copy the downloaded figures onto the official IRS form, sign and mail it. The address is under \"Where should you file\" in the form instructions (depends on state and whether you include payment).",
                 "https://www.irs.gov/forms-instructions"),
    "ssa_bso": ("SSA Business Services Online", "Free. Enter W-2s online one by one (the W-3 is generated for you) or upload an EFW2 file.",
                "https://www.ssa.gov/bso/bsowelcome.htm"),
    "iris": ("IRS IRIS", "Free. The IRS online system for 1099s; enter forms one by one or upload a CSV.", "https://www.irs.gov/filing/e-file-information-returns-with-iris"),
    "state_portal": ("State online filing", "Sign in to your state workforce / unemployment agency's site to report wages and pay, using the state account number from Settings.", ""),
    "new_hire_portal": ("State new hire reporting site", "Every state has a free online New Hire Reporting site: employee name, SSN, address, hire date and your EIN.",
                        "https://www.acf.hhs.gov/css/contact-information/state-new-hire-reporting-websites"),
    "tax_software": ("Tax software or your CPA", "Filed with your personal return. Hand the downloaded profit and loss data to your CPA or enter it in tax software.", ""),
}


@dataclass
class Row:
    label: str
    value: object
    strong: bool = False


@dataclass
class Table:
    title: str
    columns: list[str]
    rows: list[list]


@dataclass
class Package:
    deadline: Deadline
    title: str
    plain: str
    form: str
    summary: list[Row] = field(default_factory=list)
    tables: list[Table] = field(default_factory=list)
    amount_due: Decimal | None = None
    pay: list[str] = field(default_factory=list)       # METHODS keys for paying money
    file: list[str] = field(default_factory=list)      # METHODS keys for filing the report
    notes: list[str] = field(default_factory=list)

    @property
    def slug(self) -> str:
        d = self.deadline
        label = d.period_label.replace(" ", "-")
        return f"{d.due_date.isoformat()}_{d.kind}_{d.jurisdiction}_{label}".replace("/", "-")


def _quarter(label: str) -> tuple[int, int]:
    y, q = label.split("-Q")
    return int(y), int(q)


def _year(label: str) -> int:
    return int(label[:4])


FED_PAY = ["direct_pay", "eftps", "bta", "wire"]
FED_FILE = ["efile_94x", "mail_94x"]


def build(session: Session, user: User, client: Client, d: Deadline, today: dt.date | None = None) -> Package:
    title, plain = explain(d.kind, d.period_label, d.jurisdiction)
    p = Package(d, title, plain, d.description)
    kind = d.kind
    if kind == "FED_DEPOSIT":
        _fed_deposit(session, client, d, p)
    elif kind == "941":
        _f941(session, client, d, p)
    elif kind == "940":
        _f940(session, client, d, p)
    elif kind == "W-2":
        _w2(session, client, d, p)
    elif kind == "1099-NEC":
        _f1099(session, user, client, d, p)
    elif kind == "945":
        _f945(session, user, client, d, p)
    elif kind == "NEW_HIRE":
        _new_hire(session, user, client, d, p)
    elif kind == "1040-ES":
        _estimated(session, user, client, d, p, today)
    elif kind in ("1040", "1065", "1120-S", "1120"):
        _annual_return(session, client, d, p)
    elif kind == "1120-W":
        _annual_return(session, client, d, p)
        p.pay = ["direct_pay", "eftps"]
        p.file = []
    elif kind.endswith("_MBT"):
        _mbt(session, client, d, p)
    elif "_" in kind and d.jurisdiction != "US":
        _state(session, user, client, d, p)
    return p


# ---------- federal payroll ----------

def _fed_deposit(session, client, d, p: Package) -> None:
    dep = forms.federal_deposit(session, client, d.period_label)
    p.form = f"Federal tax deposit, Form 941, tax period {dep['tax_period']}"
    p.summary = [
        Row("Wages paid", f"{dep['start']} - {dep['end']}"),
        Row("Federal income tax withheld", dep["fit"]),
        Row("Social Security (employee + employer)", dep["ss"]),
        Row("Medicare (employee + employer, incl. additional)", dep["medicare"]),
        Row("Deposit due", dep["total"], strong=True),
        Row("Tax form / period to select", f"941 · {dep['tax_period']}"),
    ]
    p.tables = [Table("By pay date", ["Pay date", "Wages", "FIT",
                                                  "Social Security", "Medicare", "Total"],
                      [[r["pay_date"], cents(r["wages"]), cents(r["fit"]), cents(r["ss"]), cents(r["medicare"]),
                        cents(r["total"])] for r in dep["rows"]])]
    p.amount_due = dep["total"]
    p.pay = FED_PAY
    p.notes = ["Federal tax deposits can't be paid by credit card. After paying, click \"Mark done\" and it counts toward line 13 of your 941."]
    if not dep["rows"]:
        p.notes.insert(0, "No approved payroll in this period yet, so the amount is zero.")


def _deposits(session, client, year: int, quarter: int) -> tuple[Decimal, Decimal]:
    """(marked done, still open) deposit amounts for this quarter's wages."""
    start, end = forms.quarter_bounds(year, quarter)
    done = open_ = ZERO
    for dl in session.query(Deadline).filter(Deadline.client_id == client.id, Deadline.kind == "FED_DEPOSIT"):
        dep = forms.federal_deposit(session, client, dl.period_label)
        amt = sum((r["total"] for r in dep["rows"] if start <= r["pay_date"] <= end), ZERO)
        if dl.status == "done":
            done += amt
        else:
            open_ += amt
    return cents(done), cents(open_)


def _f941(session, client, d, p: Package) -> None:
    year, q = _quarter(d.period_label)
    f = forms.form_941(session, client, year, q)
    paid, still_open = _deposits(session, client, year, q)
    balance = f["line12_total_after_credits"] - paid
    p.form = f"Form 941 for {year} Q{q}"
    p.summary = [
        Row("Line 1 Number of employees", f["line1_employees"]),
        Row("Line 2 Wages, tips, and other compensation", f["line2_wages"]),
        Row("Line 3 Federal income tax withheld", f["line3_federal_withheld"]),
        Row("Line 5a col 1 Taxable social security wages", f["line5a_ss_wages"]),
        Row("Line 5a col 2", f["line5a_tax"]),
        Row("Line 5c col 1 Taxable Medicare wages", f["line5c_medicare_wages"]),
        Row("Line 5c col 2", f["line5c_tax"]),
        Row("Line 5d col 1 Wages subject to Additional Medicare", f["line5d_addl_medicare_wages"]),
        Row("Line 5d col 2", f["line5d_tax"]),
        Row("Line 5e Total social security and Medicare taxes", f["line5e_total"]),
        Row("Line 6 Total taxes before adjustments", f["line6_total_before_adjustments"]),
        Row("Line 7 Current quarter's adjustment for fractions of cents", f["line7_fractions_of_cents"]),
        Row("Line 10 Total taxes after adjustments", f["line10_total_after_adjustments"]),
        Row("Line 12 Total taxes after adjustments and nonrefundable credits", f["line12_total_after_credits"], True),
        Row("Line 13 Total deposits for this quarter", paid),
        Row("Line 14 Balance due" if balance >= 0 else "Line 15 Overpayment",
            abs(balance), True),
    ]
    m = f["line16_monthly_liability"]
    p.tables = [Table("Line 16 Monthly tax liability",
                      ["Month", "Liability"],
                      [["Month 1", m["month1"]], ["Month 2", m["month2"]],
                       ["Month 3", m["month3"]],
                       ["Total (must equal line 12)", m["month1"] + m["month2"] + m["month3"]]])]
    # Money already scheduled as separate deposits is not owed again with the return
    uncovered = max(balance - still_open, ZERO)
    p.amount_due = uncovered
    p.file = FED_FILE
    p.pay = FED_PAY if uncovered > 0 else []
    if client.deposit_schedule == "semiweekly":
        p.notes.append("You're a semiweekly depositor: leave line 16 blank and attach Schedule B (liability by pay date).")
    if still_open > 0:
        p.notes.append(f"${still_open:,.2f} of this quarter's federal deposits aren't marked done yet, so line 13 is low and line 14 "
                       "shows a balance. Pay those by their own deposit due dates; you don't pay them again with the 941. "
                       "Mark them done and the balance here goes to zero.")


def _f940(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    f = forms.form_940(session, client, year)
    q = f["line16_quarterly_liability"]
    p.form = f"Form 940 for {year}"
    p.summary = [
        Row("Line 1a State", f["line1a_state"] or ("Multi-state: check 1b" if f["line1b_multi_state"] else "-")),
        Row("Line 3 Total payments to all employees", f["line3_total_payments"]),
        Row("Line 4 Payments exempt from FUTA tax", f["line4_exempt_payments"]),
        Row("Line 5 Total of payments made to each employee in excess of $7,000", f["line5_over_wage_base"]),
        Row("Line 6 Subtotal", f["line6_subtotal"]),
        Row("Line 7 Total taxable FUTA wages", f["line7_taxable_futa_wages"]),
        Row("Line 8 FUTA tax before adjustments", f["line8_tax"]),
        Row("Lines 9-11 Adjustments", f["line9_10_11_adjustments"]),
        Row("Line 12 Total FUTA tax after adjustments", f["line12_total_tax"], True),
    ]
    p.tables = [Table("Line 16 FUTA tax liability by quarter", ["Quarter", "Liability"],
                      [[f"Q{i}", q[f"q{i}"]] for i in (1, 2, 3, 4)] + [["Line 17 Total", f["line17_total_liability"]]])]
    if f["deposits_required"]:
        p.tables.append(Table("FUTA deposits required (over $500)",
                              ["Quarter", "Deposit", "Amount"],
                              [[f"Q{x['quarter']}", "", x["amount"]] for x in f["deposits_required"]]))
    p.amount_due = f["line12_total_tax"]
    p.file = FED_FILE
    p.pay = FED_PAY
    p.notes = ["Line 13 is the FUTA tax you actually deposited during the year; line 14 = line 12 - line 13. "
               "Up to $500 of undeposited FUTA can be paid with the return."]


def _w2(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    w2s = forms.w2_for_year(session, client, year)
    w3 = forms.w3_for_year(session, client, year)
    p.form = f"Forms W-2 and W-3 for {year}"
    p.summary = [
        Row("W-3 box c Total number of Forms W-2", w3["box_c_total_w2s"]),
        Row("Box 1 Wages, tips, other compensation", w3["box1_wages"]),
        Row("Box 2 Federal income tax withheld", w3["box2_federal_withheld"]),
        Row("Box 3 Social security wages", w3["box3_ss_wages"]),
        Row("Box 4 Social security tax withheld", w3["box4_ss_withheld"]),
        Row("Box 5 Medicare wages and tips", w3["box5_medicare_wages"]),
        Row("Box 6 Medicare tax withheld", w3["box6_medicare_withheld"]),
        Row("Box 12a Deferred compensation", w3["box12a_deferred_comp"]),
    ]
    p.tables = [Table("Form W-2 by employee",
                      ["Employee", "SSN", "Box 1", "Box 2",
                       "Box 3", "Box 4", "Box 5", "Box 6",
                       "Box 12", "Box 15"],
                      [[w["employee_name"], w["ssn"], w["box1_wages"], w["box2_federal_withheld"], w["box3_ss_wages"],
                        w["box4_ss_withheld"], w["box5_medicare_wages"], w["box6_medicare_withheld"],
                        " ".join(f"{b['code']} {b['amount']}" for b in w["box12"]), w["box15_state"]] for w in w2s])]
    p.file = ["ssa_bso"]
    p.notes = ["Give each employee their W-2 by the due date (on paper, or electronically if they agreed) and file with the SSA. "
               "Downloads show only the last 4 of the SSN; use \"Show full SSN\" on the employee's page when filling the form.",
               "The nine launch states have no state income tax, so W-2 boxes 16-17 stay blank."]


# ---------- contractors ----------

def _f1099(session, user, client, d, p: Package) -> None:
    year = _year(d.period_label)
    data = con.forms_1099_nec(session, user, client.id, year)
    p.form = f"Form 1099-NEC for {year}"
    p.summary = [
        Row("Number of Forms 1099-NEC", len(data["forms"])),
        Row("Total box 1 Nonemployee compensation",
            cents(sum((f["box1_nonemployee_compensation"] for f in data["forms"]), ZERO))),
        Row("Total box 4 Federal income tax withheld", data["form_945_backup_withholding"]),
    ]
    p.tables = [Table("By recipient", ["Recipient", "TIN", "Box 1",
                                                 "Box 4"],
                      [[f["recipient_name"], f["recipient_tin"] or "MISSING W-9", f["box1_nonemployee_compensation"],
                        f["box4_federal_withheld"]] for f in data["forms"]])]
    p.file = ["iris"]
    p.notes = ["Threshold from 2026: $2,000 or more paid to one person in the year. Payments by card or PayPal / Venmo business "
               "accounts are reported by the payment company and don't count."]
    if any(f["missing_tin"] for f in data["forms"]):
        p.notes.insert(0, "A contractor hasn't given you a W-9. You can't file without their tax ID, so ask for the W-9 first.")


def _f945(session, user, client, d, p: Package) -> None:
    year = _year(d.period_label)
    data = con.forms_1099_nec(session, user, client.id, year)
    total = data["form_945_backup_withholding"]
    p.form = f"Form 945 for {year}"
    p.summary = [Row("Line 2 Backup withholding", total),
                 Row("Line 3 Total taxes", total, True)]
    p.tables = [Table("By payee", ["Payee", "Backup withholding"],
                      [[f["recipient_name"], f["box4_federal_withheld"]] for f in data["forms"] if f["box4_federal_withheld"]])]
    p.amount_due = total
    p.pay = FED_PAY
    p.file = FED_FILE
    p.notes = ["Deposit the withheld amounts with the IRS under the deposit rules (choose Form 945 when paying); report the year's total on Form 945."]


# ---------- state ----------

def _state(session, user, client, d, p: Package) -> None:
    year, q = _quarter(d.period_label)
    rep = forms.state_quarterly_wage_report(session, client, d.jurisdiction, year, q)
    emps = {e.id: e for e in svc.list_employees(session, user, client.id)}
    code = d.kind
    t = rep["totals"].get(code) or {}
    related = {c: v for c, v in rep["totals"].items() if c == code or (code.endswith("PFML") and c.endswith("CARES"))
               or (code.endswith("SUI") and c.endswith("SUI_EE"))}
    gross = cents(sum((e["gross_wages"] for e in rep["employees"]), ZERO))
    p.form = d.description
    sa = next((s for s in client.state_accounts if s.state == d.jurisdiction), None)
    p.summary = [Row("State account number", (sa.sui_account_number if sa else None) or "not set"),
                 Row("Total gross wages this quarter", gross),
                 Row("Taxable wages", cents(t.get("taxable_wages", ZERO)))]
    due = ZERO
    for c, v in related.items():
        p.summary.append(Row(f"{c} employee share", cents(v["employee"])))
        p.summary.append(Row(f"{c} employer share", cents(v["employer"])))
        due += v["employee"] + v["employer"]
    p.summary.append(Row("Total due", cents(due), True))
    p.tables = [Table("Wage detail by employee",
                      ["Employee", "SSN", "Gross wages", "Taxable wages"],
                      [[f"{emps[e['employee_id']].first_name} {emps[e['employee_id']].last_name}" if e["employee_id"] in emps else e["employee_id"],
                        f"XXX-XX-{emps[e['employee_id']].ssn_last4}" if e["employee_id"] in emps else "",
                        cents(e["gross_wages"]), cents(e["taxable_wages"].get(code, ZERO))] for e in rep["employees"]])]
    p.amount_due = cents(due)
    p.pay = ["state_portal"]
    p.file = ["state_portal"]
    if sa is None or sa.sui_rate is None:
        p.notes.append("Your state unemployment rate isn't set, so the new-employer default rate was used. Enter it in Settings "
                       "when the state sends your rate notice; the amounts update automatically.")


def _mbt(session, client, d, p: Package) -> None:
    year, q = _quarter(d.period_label)
    m = forms.nv_modified_business_tax(session, client, year, q)
    p.form = f"Nevada Modified Business Tax, {year} Q{q}"
    p.summary = [Row("Gross wages", m["gross_wages"]),
                 Row("Health benefits deduction", m["health_benefits_deduction"]),
                 Row("Taxable wages", m["taxable_wages"]),
                 Row("Tax due", m["tax_due"], True)]
    p.amount_due = m["tax_due"]
    p.pay = p.file = ["state_portal"]


def _new_hire(session, user, client, d, p: Package) -> None:
    emp = svc.get_employee(session, user, int(d.period_label.split("-")[1]))
    addr = emp.address or {}
    p.form = f"New hire report ({d.jurisdiction})"
    p.summary = [
        Row("Employee name", f"{emp.first_name} {emp.last_name}"),
        Row("SSN", f"XXX-XX-{emp.ssn_last4}"),
        Row("Address", ", ".join(x for x in (addr.get("street"), addr.get("city"), addr.get("state"), addr.get("zip")) if x) or "not set"),
        Row("Date of hire", emp.hire_date),
        Row("Work state", emp.work_state),
        Row("Employer name", client.legal_name),
        Row("Employer FEIN", f"**-***{client.ein_last4}" if client.ein_last4 else "not set"),
    ]
    p.file = ["new_hire_portal"]


# ---------- owner and business returns ----------

def _estimated(session, user, client, d, p: Package, today) -> None:
    year = _year(d.period_label)
    n = int(d.period_label.rsplit("-", 1)[1]) if "-" in d.period_label else 1
    ov = svc.owner_tax_overview(session, user, client.id, year, today)
    plan = ov["estimated_tax_plan"]
    p.form = f"Form 1040-ES estimated tax, installment {n}"
    p.summary = [Row("Profit to date", ov["profit_to_date"]),
                 Row("Projected profit", ov["projected_profit"])]
    if ov["self_employment_tax"]:
        p.summary.append(Row("Estimated self-employment tax", ov["self_employment_tax"].total))
    if plan:
        inst = next((i for i in plan.installments if i.number == n), None)
        p.summary += [Row("Required annual payment (safe harbor)", plan.required_annual),
                      Row(f"Installment {n} due", inst.amount if inst else ZERO, True),
                      Row(f"Installment {n} paid", inst.paid if inst else ZERO)]
        p.tables = [Table("Installments", ["No.", "Due", "Amount", "Paid"],
                          [[i.number, i.due, i.amount, i.paid] for i in plan.installments])]
        p.amount_due = max((inst.amount - inst.paid) if inst else ZERO, ZERO)
    else:
        p.notes.append("Enter last year's personal tax under \"Your own taxes\" on the Taxes page to get the safe-harbor amount.")
    p.pay = ["direct_pay_individual", "irs_online_account", "eftps"]


SCHEDULE_C = {
    "4000": "Line 1 Gross receipts",
    "6000": "Line 26 Wages",
    "6100": "Line 23 Taxes and licenses",
    "6200": "Line 11 Contract labor",
    "6300": "Line 22 Supplies",
    "6400": "Line 9 Car and truck expenses",
    "6500": "Line 15 Insurance",
    "6600": "Line 20b Rent / Line 25 Utilities",
    "6700": "Line 22 Supplies (small tools)",
    "6900": "Line 27a Other expenses",
}


def _annual_return(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    pl = ledger.income_statement(session, client, dt.date(year, 1, 1), dt.date(year, 12, 31))
    p.form = {"1040": f"Schedule C (Form 1040) data for {year}", "1065": f"Form 1065 data for {year}",
                 "1120-S": f"Form 1120-S data for {year}", "1120": f"Form 1120 data for {year}"}.get(d.kind, d.description)
    p.summary = [Row("Total income", cents(pl["income"])), Row("Total expenses", cents(pl["expense"])),
                 Row("Net profit", cents(pl["net_income"]), True)]
    mapping = SCHEDULE_C if d.kind == "1040" else {}
    p.tables = [Table("By account", ["Account", "Line", "Amount"],
                      [[f"{b.number} {b.name}", mapping.get(b.number, ""),
                        cents(b.net)] for b in pl["rows"] if b.net])]
    p.file = ["tax_software"]
    p.notes = ["This is data from your books, not a complete return. The account-to-line mapping is the usual one; confirm it "
               "with your CPA or tax software."]
    if uncategorized := ledger.uncategorized(session, client):
        p.notes.insert(0, f"{len(uncategorized)} bank transactions are still uncategorized, so profit may be off. Categorize them in Books first.")


# ---------- downloads ----------

def _fmt(v) -> str:
    if isinstance(v, Decimal):
        return f"{v:.2f}"
    if v is None:
        return ""
    return str(v)


def to_csv(client: Client, p: Package) -> bytes:
    """UTF-8 with BOM so Excel detects the encoding."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([client.legal_name, f"EIN **-***{client.ein_last4}" if client.ein_last4 else ""])
    w.writerow([p.form, f"Due {p.deadline.due_date}"])
    w.writerow([])
    w.writerow(["Item", "Value"])
    for r in p.summary:
        w.writerow([r.label, _fmt(r.value)])
    for t in p.tables:
        w.writerow([])
        w.writerow([t.title])
        w.writerow(t.columns)
        for row in t.rows:
            w.writerow([_fmt(v) for v in row])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _ascii(s: str) -> str:
    """Built-in PDF fonts are Latin-1 only."""
    s = s.replace("\u2013", "-").replace("\u2014", "-")
    return s.encode("latin-1", "replace").decode("latin-1")


def to_pdf(client: Client, p: Package) -> bytes:
    """Worksheet with official line numbers, ready to copy onto the IRS / state form."""
    from fpdf import FPDF

    pdf = FPDF(format="Letter")
    pdf.set_auto_page_break(True, 15)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, _ascii(p.form), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    ein = f"EIN **-***{client.ein_last4}" if client.ein_last4 else "EIN not set"
    pdf.cell(0, 6, _ascii(f"{client.legal_name} | {ein} | Due {p.deadline.due_date}"), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, f"Prepared {dt.date.today()} from approved payroll and books. Worksheet - not an official IRS form.",
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    width = pdf.w - pdf.l_margin - pdf.r_margin
    for r in p.summary:
        pdf.set_font("Helvetica", "B" if r.strong else "", 10)
        value = _fmt(r.value)
        if isinstance(r.value, Decimal):
            value = f"${r.value:,.2f}"
        pdf.cell(width * 0.72, 7, _ascii(r.label), border="B")
        pdf.cell(width * 0.28, 7, _ascii(value), border="B", align="R", new_x="LMARGIN", new_y="NEXT")
    for t in p.tables:
        pdf.ln(5)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, _ascii(t.title), new_x="LMARGIN", new_y="NEXT")
        cols = len(t.columns)
        cw = width / cols
        pdf.set_font("Helvetica", "B", 8 if cols > 6 else 9)
        for col in t.columns:
            pdf.cell(cw, 6, _ascii(col), border="B")
        pdf.ln()
        pdf.set_font("Helvetica", "", 8 if cols > 6 else 9)
        for row in t.rows:
            for v in row:
                text = f"{v:,.2f}" if isinstance(v, Decimal) else _fmt(v)
                pdf.cell(cw, 6, _ascii(text)[:40], border="B", align="R" if isinstance(v, Decimal) else "L")
            pdf.ln()
    return bytes(pdf.output())


def year_zip(session: Session, user: User, client: Client, year: int, today: dt.date | None = None) -> bytes:
    """Every deadline of the year (through April of the next year), CSV + PDF each, plus an index."""
    svc.generate_deadlines(session, user, client.id, year)
    deadlines = svc.list_deadlines(session, user, dt.date(year, 1, 1), dt.date(year + 1, 4, 30), client.id)
    buf = io.BytesIO()
    index = io.StringIO()
    iw = csv.writer(index)
    iw.writerow(["Due", "Item", "Form", "Amount due", "Status", "File"])
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for d in deadlines:
            p = build(session, user, client, d, today)
            z.writestr(f"{p.slug}.csv", to_csv(client, p))
            z.writestr(f"{p.slug}.pdf", to_pdf(client, p))
            iw.writerow([d.due_date, p.title, p.form, _fmt(p.amount_due), d.status, p.slug])
        z.writestr("00_index.csv", ("﻿" + index.getvalue()).encode("utf-8"))
    return buf.getvalue()


def amount(value) -> Decimal:
    return cents(D(value))
