"""Filing packages: everything a business needs for one deadline.

For each deadline on the tax page this builds the numbers (from approved pay
stubs, contractor payments and the ledger), how to submit or pay it, and a
downloadable CSV and PDF. Labels are kept in Chinese for the screen and in
English for the PDF and CSV, because the official forms are in English.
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
    "eftps": ("EFTPS", "免费。IRS 和财政部的电子缴税系统，第一次要先注册（会寄 PIN），要提前 1 个工作日、美东晚 8 点前预约。",
              "https://www.eftps.gov"),
    "direct_pay": ("IRS Direct Pay（企业付款）", "免费，不用注册，直接从公司银行账户扣款。付款类型选 Federal Tax Deposit，可交 941、940、945。每 24 小时最多 5 笔。",
                   "https://directpay.irs.gov/directpay/businesspayment?lang=en"),
    "bta": ("IRS 企业账户（Business Tax Account）", "在 IRS 网站登录公司账户，可以付款、看缴款记录和欠款。",
            "https://www.irs.gov/businesses/business-tax-account"),
    "wire": ("当日电汇（Same-day wire）", "错过 EFTPS 预约时间时的补救办法，通过银行电汇，银行可能收手续费，要先和银行安排好。",
             "https://www.irs.gov/payments/pay-taxes-by-same-day-wire"),
    "direct_pay_individual": ("IRS Direct Pay（个人）", "免费，从个人银行账户付，付款原因选 Estimated Tax，表格选 1040-ES。",
                              "https://www.irs.gov/payments/direct-pay-with-bank-account"),
    "irs_online_account": ("IRS 个人在线账户", "登录后可以付款并查看已交的预估税。", "https://www.irs.gov/payments/your-online-account"),
    "efile_94x": ("电子申报（IRS 认可的软件或报税代理）", "IRS 没有给企业免费直接上传 941/940/945 的网站，要通过 IRS 认可的申报软件或报税专业人士提交，可能收费。",
                  "https://www.irs.gov/businesses/e-file-employment-tax-forms"),
    "mail_94x": ("邮寄纸质表", "把下载的数字抄到 IRS 官方表格上签字邮寄。寄送地址看表格说明里的 Where should you file（按州和是否附款不同）。",
                 "https://www.irs.gov/forms-instructions"),
    "ssa_bso": ("SSA Business Services Online", "免费。社保局网站，可以在线逐张填 W-2（系统自动生成 W-3），也可以上传 EFW2 文件。",
                "https://www.ssa.gov/bso/bsowelcome.htm"),
    "iris": ("IRS IRIS 系统", "免费。IRS 的 1099 在线申报系统，可以逐张填或上传 CSV。", "https://www.irs.gov/filing/e-file-information-returns-with-iris"),
    "state_portal": ("州政府网上申报", "登录本州劳动 / 失业保险机构的网站报工资并缴费，号码用“公司设置”里的州账号。", ""),
    "new_hire_portal": ("州新员工报告网站", "各州都有免费的网上新员工报告（New Hire Reporting），填员工姓名、SSN、地址、入职日期和公司 EIN。",
                        "https://www.acf.hhs.gov/css/contact-information/state-new-hire-reporting-websites"),
    "tax_software": ("个人报税软件或 CPA", "和个人 1040 一起报。下载的损益数据可以直接交给 CPA 或填进报税软件。", ""),
}


@dataclass
class Row:
    zh: str
    en: str
    value: object
    strong: bool = False


@dataclass
class Table:
    zh: str
    en: str
    columns: list[tuple[str, str]]
    rows: list[list]


@dataclass
class Package:
    deadline: Deadline
    title: str
    plain: str
    form_en: str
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
    p.form_en = f"Federal tax deposit, Form 941, tax period {dep['tax_period']}"
    p.summary = [
        Row("工资期间", "Wages paid", f"{dep['start']} – {dep['end']}"),
        Row("代扣的联邦所得税", "Federal income tax withheld", dep["fit"]),
        Row("社保（员工 6.2% + 公司 6.2%）", "Social Security (employee + employer)", dep["ss"]),
        Row("医保（员工 + 公司，含附加医保）", "Medicare (employee + employer, incl. additional)", dep["medicare"]),
        Row("这次要交", "Deposit due", dep["total"], strong=True),
        Row("付款时选的表格 / 期间", "Tax form / period to select", f"941 · {dep['tax_period']}"),
    ]
    p.tables = [Table("按发薪日", "By pay date", [("发薪日", "Pay date"), ("工资", "Wages"), ("联邦所得税", "FIT"),
                                                  ("社保", "Social Security"), ("医保", "Medicare"), ("合计", "Total")],
                      [[r["pay_date"], cents(r["wages"]), cents(r["fit"]), cents(r["ss"]), cents(r["medicare"]),
                        cents(r["total"])] for r in dep["rows"]])]
    p.amount_due = dep["total"]
    p.pay = FED_PAY
    p.notes = ["这笔钱不能用信用卡交。交完后点“标记完成”，941 表上的“已缴”就会自动算进去。"]
    if not dep["rows"]:
        p.notes.insert(0, "这个期间还没有已确认的发薪，所以金额是 0。")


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
    p.form_en = f"Form 941 for {year} Q{q}"
    p.summary = [
        Row("第 1 行 · 有工资的员工数（含 3/6/9/12 月 12 日的工资期）", "Line 1 Number of employees", f["line1_employees"]),
        Row("第 2 行 · 工资总额", "Line 2 Wages, tips, and other compensation", f["line2_wages"]),
        Row("第 3 行 · 代扣联邦所得税", "Line 3 Federal income tax withheld", f["line3_federal_withheld"]),
        Row("第 5a 行 · 社保工资（第 1 栏）", "Line 5a col 1 Taxable social security wages", f["line5a_ss_wages"]),
        Row("第 5a 行 · × 0.124（第 2 栏）", "Line 5a col 2", f["line5a_tax"]),
        Row("第 5c 行 · 医保工资（第 1 栏）", "Line 5c col 1 Taxable Medicare wages", f["line5c_medicare_wages"]),
        Row("第 5c 行 · × 0.029（第 2 栏）", "Line 5c col 2", f["line5c_tax"]),
        Row("第 5d 行 · 附加医保工资（第 1 栏）", "Line 5d col 1 Wages subject to Additional Medicare", f["line5d_addl_medicare_wages"]),
        Row("第 5d 行 · × 0.009（第 2 栏）", "Line 5d col 2", f["line5d_tax"]),
        Row("第 5e 行 · 合计", "Line 5e Total social security and Medicare taxes", f["line5e_total"]),
        Row("第 6 行 · 调整前税额", "Line 6 Total taxes before adjustments", f["line6_total_before_adjustments"]),
        Row("第 7 行 · 分位差额调整", "Line 7 Current quarter's adjustment for fractions of cents", f["line7_fractions_of_cents"]),
        Row("第 10 行 · 调整后税额", "Line 10 Total taxes after adjustments", f["line10_total_after_adjustments"]),
        Row("第 12 行 · 抵免后税额", "Line 12 Total taxes after adjustments and nonrefundable credits", f["line12_total_after_credits"], True),
        Row("第 13 行 · 本季已缴（已标完成的存款）", "Line 13 Total deposits for this quarter", paid),
        Row("第 14 行 · 还欠" if balance >= 0 else "第 15 行 · 多交", "Line 14 Balance due" if balance >= 0 else "Line 15 Overpayment",
            abs(balance), True),
    ]
    m = f["line16_monthly_liability"]
    p.tables = [Table("第 16 行 · 每月应缴（按月存款的公司填）", "Line 16 Monthly tax liability",
                      [("月份", "Month"), ("应缴", "Liability")],
                      [["第 1 个月 / Month 1", m["month1"]], ["第 2 个月 / Month 2", m["month2"]],
                       ["第 3 个月 / Month 3", m["month3"]],
                       ["合计 / Total (must equal line 12)", m["month1"] + m["month2"] + m["month3"]]])]
    # Money already scheduled as separate deposits is not owed again with the return
    uncovered = max(balance - still_open, ZERO)
    p.amount_due = uncovered
    p.file = FED_FILE
    p.pay = FED_PAY if uncovered > 0 else []
    if client.deposit_schedule == "semiweekly":
        p.notes.append("你是每半周存款，第 16 行不用填，要附 Schedule B（按发薪日列应缴）。")
    if still_open > 0:
        p.notes.append(f"本季还有 ${still_open:,.2f} 的联邦工资税存款没标“完成”，所以第 13 行偏少、第 14 行显示还欠。"
                       "这些钱按各自的“交联邦工资税”截止日交就行，不用随 941 再交一次；交完标完成，这里自动变 0。")


def _f940(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    f = forms.form_940(session, client, year)
    q = f["line16_quarterly_liability"]
    p.form_en = f"Form 940 for {year}"
    p.summary = [
        Row("第 1a 行 · 交州失业保险的州", "Line 1a State", f["line1a_state"] or ("多州，勾 1b" if f["line1b_multi_state"] else "—")),
        Row("第 3 行 · 付给员工的全部工资", "Line 3 Total payments to all employees", f["line3_total_payments"]),
        Row("第 4 行 · 免 FUTA 的部分（如 125 医保扣款）", "Line 4 Payments exempt from FUTA tax", f["line4_exempt_payments"]),
        Row("第 5 行 · 每人超过 $7,000 的部分", "Line 5 Total of payments made to each employee in excess of $7,000", f["line5_over_wage_base"]),
        Row("第 6 行 · 4 + 5", "Line 6 Subtotal", f["line6_subtotal"]),
        Row("第 7 行 · 应税 FUTA 工资", "Line 7 Total taxable FUTA wages", f["line7_taxable_futa_wages"]),
        Row("第 8 行 · × 0.006", "Line 8 FUTA tax before adjustments", f["line8_tax"]),
        Row("第 9–11 行 · 调整（首批 9 个州都没有减免扣减）", "Lines 9-11 Adjustments", f["line9_10_11_adjustments"]),
        Row("第 12 行 · 全年 FUTA 税", "Line 12 Total FUTA tax after adjustments", f["line12_total_tax"], True),
    ]
    p.tables = [Table("第 16 行 · 每季度应缴", "Line 16 FUTA tax liability by quarter", [("季度", "Quarter"), ("应缴", "Liability")],
                      [[f"Q{i}", q[f"q{i}"]] for i in (1, 2, 3, 4)] + [["第 17 行 合计 / Line 17 Total", f["line17_total_liability"]]])]
    if f["deposits_required"]:
        p.tables.append(Table("需要提前存的 FUTA（累计超过 $500 的季度）", "FUTA deposits required (over $500)",
                              [("季度", "Quarter"), ("最晚存款日：季度后一个月的最后一天", "Deposit"), ("金额", "Amount")],
                              [[f"Q{x['quarter']}", "", x["amount"]] for x in f["deposits_required"]]))
    p.amount_due = f["line12_total_tax"]
    p.file = FED_FILE
    p.pay = FED_PAY
    p.notes = ["第 13 行（全年已存的 FUTA）要按你实际存过的金额填，第 14 行 = 第 12 行 − 第 13 行。累计不超过 $500 的部分可以随表一起交。"]


def _w2(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    w2s = forms.w2_for_year(session, client, year)
    w3 = forms.w3_for_year(session, client, year)
    p.form_en = f"Forms W-2 and W-3 for {year}"
    p.summary = [
        Row("W-2 张数（W-3 c 栏）", "W-3 box c Total number of Forms W-2", w3["box_c_total_w2s"]),
        Row("1 工资", "Box 1 Wages, tips, other compensation", w3["box1_wages"]),
        Row("2 联邦所得税", "Box 2 Federal income tax withheld", w3["box2_federal_withheld"]),
        Row("3 社保工资", "Box 3 Social security wages", w3["box3_ss_wages"]),
        Row("4 社保税", "Box 4 Social security tax withheld", w3["box4_ss_withheld"]),
        Row("5 医保工资", "Box 5 Medicare wages and tips", w3["box5_medicare_wages"]),
        Row("6 医保税", "Box 6 Medicare tax withheld", w3["box6_medicare_withheld"]),
        Row("12a 递延工资（401k）", "Box 12a Deferred compensation", w3["box12a_deferred_comp"]),
    ]
    p.tables = [Table("每名员工的 W-2", "Form W-2 by employee",
                      [("员工", "Employee"), ("SSN", "SSN"), ("1 工资", "Box 1"), ("2 联邦所得税", "Box 2"),
                       ("3 社保工资", "Box 3"), ("4 社保税", "Box 4"), ("5 医保工资", "Box 5"), ("6 医保税", "Box 6"),
                       ("12", "Box 12"), ("15 州", "Box 15")],
                      [[w["employee_name"], w["ssn"], w["box1_wages"], w["box2_federal_withheld"], w["box3_ss_wages"],
                        w["box4_ss_withheld"], w["box5_medicare_wages"], w["box6_medicare_withheld"],
                        " ".join(f"{b['code']} {b['amount']}" for b in w["box12"]), w["box15_state"]] for w in w2s])]
    p.file = ["ssa_bso"]
    p.notes = ["W-2 要在截止日前发给员工（纸质或员工同意的电子版），同时报给社保局。下载里 SSN 只显示后四位，填表时到员工资料里点“显示完整 SSN”。",
               "首批 9 个州没有州所得税，W-2 第 16–17 栏留空。"]


# ---------- contractors ----------

def _f1099(session, user, client, d, p: Package) -> None:
    year = _year(d.period_label)
    data = con.forms_1099_nec(session, user, client.id, year)
    p.form_en = f"Form 1099-NEC for {year}"
    p.summary = [
        Row("要开的 1099-NEC 张数", "Number of Forms 1099-NEC", len(data["forms"])),
        Row("第 1 栏合计（非雇员报酬）", "Total box 1 Nonemployee compensation",
            cents(sum((f["box1_nonemployee_compensation"] for f in data["forms"]), ZERO))),
        Row("第 4 栏合计（联邦所得税预扣）", "Total box 4 Federal income tax withheld", data["form_945_backup_withholding"]),
    ]
    p.tables = [Table("每个承包商", "By recipient", [("收款人", "Recipient"), ("税号", "TIN"), ("1 非雇员报酬", "Box 1"),
                                                 ("4 联邦预扣", "Box 4")],
                      [[f["recipient_name"], f["recipient_tin"] or "MISSING W-9", f["box1_nonemployee_compensation"],
                        f["box4_federal_withheld"]] for f in data["forms"]])]
    p.file = ["iris"]
    p.notes = ["门槛：2026 年起一年付同一人满 $2,000；刷卡、PayPal / Venmo 商家收款付的钱由支付平台报，不算在内。"]
    if any(f["missing_tin"] for f in data["forms"]):
        p.notes.insert(0, "有承包商还没交 W-9，没有税号不能报，先去要 W-9。")


def _f945(session, user, client, d, p: Package) -> None:
    year = _year(d.period_label)
    data = con.forms_1099_nec(session, user, client.id, year)
    total = data["form_945_backup_withholding"]
    p.form_en = f"Form 945 for {year}"
    p.summary = [Row("第 2 行 · 备用预扣（24%）", "Line 2 Backup withholding", total),
                 Row("第 3 行 · 合计税额", "Line 3 Total taxes", total, True)]
    p.tables = [Table("按承包商", "By payee", [("收款人", "Payee"), ("扣下的 24%", "Backup withholding")],
                      [[f["recipient_name"], f["box4_federal_withheld"]] for f in data["forms"] if f["box4_federal_withheld"]])]
    p.amount_due = total
    p.pay = FED_PAY
    p.file = FED_FILE
    p.notes = ["扣下的钱要按存款规则交给 IRS（付款时表格选 945），全年合计在 945 上报。"]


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
    p.form_en = d.description
    sa = next((s for s in client.state_accounts if s.state == d.jurisdiction), None)
    p.summary = [Row("州账号", "State account number", (sa.sui_account_number if sa else None) or "未填 / not set"),
                 Row("本季工资总额", "Total gross wages this quarter", gross),
                 Row("应税工资", "Taxable wages", cents(t.get("taxable_wages", ZERO)))]
    due = ZERO
    for c, v in related.items():
        p.summary.append(Row(f"{c} 员工承担", f"{c} employee share", cents(v["employee"])))
        p.summary.append(Row(f"{c} 公司承担", f"{c} employer share", cents(v["employer"])))
        due += v["employee"] + v["employer"]
    p.summary.append(Row("本季应缴", "Total due", cents(due), True))
    p.tables = [Table("每名员工", "Wage detail by employee",
                      [("员工", "Employee"), ("SSN", "SSN"), ("工资", "Gross wages"), ("应税工资", "Taxable wages")],
                      [[f"{emps[e['employee_id']].first_name} {emps[e['employee_id']].last_name}" if e["employee_id"] in emps else e["employee_id"],
                        f"XXX-XX-{emps[e['employee_id']].ssn_last4}" if e["employee_id"] in emps else "",
                        cents(e["gross_wages"]), cents(e["taxable_wages"].get(code, ZERO))] for e in rep["employees"]])]
    p.amount_due = cents(due)
    p.pay = ["state_portal"]
    p.file = ["state_portal"]
    if sa is None or sa.sui_rate is None:
        p.notes.append("还没填本州失业保险费率，现在按新公司默认费率算的。收到州政府的费率通知后到“公司设置”里填上，金额会自动更新。")


def _mbt(session, client, d, p: Package) -> None:
    year, q = _quarter(d.period_label)
    m = forms.nv_modified_business_tax(session, client, year, q)
    p.form_en = f"Nevada Modified Business Tax, {year} Q{q}"
    p.summary = [Row("内华达本季工资", "Gross wages", m["gross_wages"]),
                 Row("可扣的员工医保", "Health benefits deduction", m["health_benefits_deduction"]),
                 Row("应税工资（超过 $50,000 的部分）", "Taxable wages", m["taxable_wages"]),
                 Row("应缴 1.17%", "Tax due", m["tax_due"], True)]
    p.amount_due = m["tax_due"]
    p.pay = p.file = ["state_portal"]


def _new_hire(session, user, client, d, p: Package) -> None:
    emp = svc.get_employee(session, user, int(d.period_label.split("-")[1]))
    addr = emp.address or {}
    p.form_en = f"New hire report ({d.jurisdiction})"
    p.summary = [
        Row("员工姓名", "Employee name", f"{emp.first_name} {emp.last_name}"),
        Row("SSN", "SSN", f"XXX-XX-{emp.ssn_last4}"),
        Row("地址", "Address", ", ".join(x for x in (addr.get("street"), addr.get("city"), addr.get("state"), addr.get("zip")) if x) or "未填"),
        Row("入职日期（第一天上班）", "Date of hire", emp.hire_date),
        Row("工作州", "Work state", emp.work_state),
        Row("公司名称", "Employer name", client.legal_name),
        Row("公司 EIN", "Employer FEIN", f"**-***{client.ein_last4}" if client.ein_last4 else "未填"),
    ]
    p.file = ["new_hire_portal"]


# ---------- owner and business returns ----------

def _estimated(session, user, client, d, p: Package, today) -> None:
    year = _year(d.period_label)
    n = int(d.period_label.rsplit("-", 1)[1]) if "-" in d.period_label else 1
    ov = svc.owner_tax_overview(session, user, client.id, year, today)
    plan = ov["estimated_tax_plan"]
    p.form_en = f"Form 1040-ES estimated tax, installment {n}"
    p.summary = [Row("到目前的利润", "Profit to date", ov["profit_to_date"]),
                 Row("按目前速度估算全年利润", "Projected profit", ov["projected_profit"])]
    if ov["self_employment_tax"]:
        p.summary.append(Row("自雇税估算（Schedule SE）", "Estimated self-employment tax", ov["self_employment_tax"].total))
    if plan:
        inst = next((i for i in plan.installments if i.number == n), None)
        p.summary += [Row("全年要预交（安全港）", "Required annual payment (safe harbor)", plan.required_annual),
                      Row(f"第 {n} 期应交", f"Installment {n} due", inst.amount if inst else ZERO, True),
                      Row(f"第 {n} 期已交", f"Installment {n} paid", inst.paid if inst else ZERO)]
        p.tables = [Table("四期安排", "Installments", [("期", "No."), ("截止", "Due"), ("应交", "Amount"), ("已交", "Paid")],
                          [[i.number, i.due, i.amount, i.paid] for i in plan.installments])]
        p.amount_due = max((inst.amount - inst.paid) if inst else ZERO, ZERO)
    else:
        p.notes.append("还没填你去年的个人税额，算不出安全港金额。在下面“老板自己的税”里填上。")
    p.pay = ["direct_pay_individual", "irs_online_account", "eftps"]


SCHEDULE_C = {
    "4000": ("第 1 行 · 营业收入", "Line 1 Gross receipts"),
    "6000": ("第 26 行 · 员工工资", "Line 26 Wages"),
    "6100": ("第 23 行 · 税费（公司工资税）", "Line 23 Taxes and licenses"),
    "6200": ("第 11 行 · 外包劳务", "Line 11 Contract labor"),
    "6300": ("第 22 行 · 材料和用品（如有存货改填 Part III）", "Line 22 Supplies"),
    "6400": ("第 9 行 · 车辆", "Line 9 Car and truck expenses"),
    "6500": ("第 15 行 · 保险", "Line 15 Insurance"),
    "6600": ("第 20b / 25 行 · 租金和水电", "Line 20b Rent / Line 25 Utilities"),
    "6700": ("第 22 行 · 小型工具（大件设备要折旧）", "Line 22 Supplies (small tools)"),
    "6900": ("第 27a 行 · 其他费用", "Line 27a Other expenses"),
}


def _annual_return(session, client, d, p: Package) -> None:
    year = _year(d.period_label)
    pl = ledger.income_statement(session, client, dt.date(year, 1, 1), dt.date(year, 12, 31))
    p.form_en = {"1040": f"Schedule C (Form 1040) data for {year}", "1065": f"Form 1065 data for {year}",
                 "1120-S": f"Form 1120-S data for {year}", "1120": f"Form 1120 data for {year}"}.get(d.kind, d.description)
    p.summary = [Row("收入", "Total income", cents(pl["income"])), Row("费用", "Total expenses", cents(pl["expense"])),
                 Row("净利润", "Net profit", cents(pl["net_income"]), True)]
    mapping = SCHEDULE_C if d.kind == "1040" else {}
    p.tables = [Table("按科目", "By account", [("科目", "Account"), ("填到", "Line"), ("金额", "Amount")],
                      [[f"{b.number} {b.name}", " / ".join(mapping.get(b.number, ("", ""))) if mapping else "",
                        cents(b.net)] for b in pl["rows"] if b.net])]
    p.file = ["tax_software"]
    p.notes = ["这是按账本整理的数据，不是完整的报税表。科目对应的行号是常见做法，交给 CPA 或填软件前请确认。"]
    if uncategorized := ledger.uncategorized(session, client):
        p.notes.insert(0, f"账本里还有 {len(uncategorized)} 笔银行流水没分类，利润可能不准，先去“账本”分好类。")


# ---------- downloads ----------

def _fmt(v) -> str:
    if isinstance(v, Decimal):
        return f"{v:.2f}"
    if v is None:
        return ""
    return str(v)


def to_csv(client: Client, p: Package) -> bytes:
    """UTF-8 with BOM so Excel opens Chinese correctly."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([client.legal_name, f"EIN **-***{client.ein_last4}" if client.ein_last4 else ""])
    w.writerow([p.form_en, f"Due {p.deadline.due_date}"])
    w.writerow([])
    w.writerow(["项目", "Item", "金额 / 值 Value"])
    for r in p.summary:
        w.writerow([r.zh, r.en, _fmt(r.value)])
    for t in p.tables:
        w.writerow([])
        w.writerow([t.zh, t.en])
        w.writerow([f"{zh} {en}" if zh != en else en for zh, en in t.columns])
        for row in t.rows:
            w.writerow([_fmt(v) for v in row])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _ascii(s: str) -> str:
    """Built-in PDF fonts are Latin-1 only: for "中文 / English" cells keep the English part."""
    s = s.replace("\u2013", "-").replace("\u2014", "-")
    try:
        s.encode("latin-1")
    except UnicodeEncodeError:
        if " / " in s:
            s = s.rsplit(" / ", 1)[1]
        s = {"未填": "not set", "未填 / not set": "not set"}.get(s, s)
    return s.encode("latin-1", "replace").decode("latin-1").replace("–", "-")


def to_pdf(client: Client, p: Package) -> bytes:
    """English worksheet with official line numbers, ready to copy onto the
    IRS / state form. (Built-in PDF fonts have no Chinese glyphs.)"""
    from fpdf import FPDF

    pdf = FPDF(format="Letter")
    pdf.set_auto_page_break(True, 15)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 8, _ascii(p.form_en), new_x="LMARGIN", new_y="NEXT")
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
        pdf.cell(width * 0.72, 7, _ascii(r.en), border="B")
        pdf.cell(width * 0.28, 7, _ascii(value), border="B", align="R", new_x="LMARGIN", new_y="NEXT")
    for t in p.tables:
        pdf.ln(5)
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 7, _ascii(t.en), new_x="LMARGIN", new_y="NEXT")
        cols = len(t.columns)
        cw = width / cols
        pdf.set_font("Helvetica", "B", 8 if cols > 6 else 9)
        for _, en in t.columns:
            pdf.cell(cw, 6, _ascii(en), border="B")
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
    iw.writerow(["截止 Due", "项目 Item", "说明 Form", "应缴 Amount due", "状态 Status", "文件 File"])
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for d in deadlines:
            p = build(session, user, client, d, today)
            z.writestr(f"{p.slug}.csv", to_csv(client, p))
            z.writestr(f"{p.slug}.pdf", to_pdf(client, p))
            iw.writerow([d.due_date, p.title, p.form_en, _fmt(p.amount_due), d.status, p.slug])
        z.writestr("00_index.csv", ("﻿" + index.getvalue()).encode("utf-8"))
    return buf.getvalue()


def amount(value) -> Decimal:
    return cents(D(value))
