"""Plain-language explanations of each deadline, for business owners who
are not tax people."""

from __future__ import annotations

HELP = {
    "941": ("File Form 941 for Q{q}", "Tells the IRS how much federal income tax, Social Security and Medicare you withheld from wages this quarter, and how much you deposited."),
    "940": ("File Form 940 (annual FUTA)", "Federal unemployment tax for the year: 0.6% on the first $7,000 of each employee's wages."),
    "W-2": ("Give W-2s to employees and file with the SSA", "One per employee with the year's wages and taxes withheld. Employees use it to file their personal return."),
    "FED_DEPOSIT": ("Deposit federal payroll taxes", "Send the federal income tax you withheld plus both halves of Social Security and Medicare to the IRS, by IRS Direct Pay, EFTPS or your IRS business tax account. Late deposits are penalized."),
    "NEW_HIRE": ("Report a new hire", "Report each new employee to the state within 20 days of hire (used to enforce child support)."),
    "1099-NEC": ("Send 1099-NECs to contractors and file with the IRS", "Required when you paid one contractor $2,000 or more in the year (from 2026). Payments by card or payment apps don't count."),
    "945": ("File Form 945 (backup withholding)", "Reports the 24% you withheld from contractors who didn't give you a W-9."),
    "1040-ES": ("Pay your estimated tax (installment {n})", "Nobody withholds tax from your business profit, so you prepay it each quarter. Paying last year's tax in four parts avoids the penalty."),
    "1040": ("File your personal return (with Schedule C)", "An LLC's or sole proprietor's income and expenses go on Schedule C, filed with your personal Form 1040."),
    "1065": ("File partnership return (Form 1065)", "The partnership itself pays no income tax, but it files a return and gives each partner a K-1."),
    "1120-S": ("File S corporation return (Form 1120-S)", "The S corporation usually pays no income tax itself, but it files a return and gives each shareholder a K-1."),
    "1120": ("File corporate income tax return (Form 1120)", "A C corporation pays 21% federal income tax on its profit."),
    "1120-W": ("Pay corporate estimated tax (installment {n})", "A C corporation expecting $500 or more of tax for the year prepays it in four installments."),
}

STATE_HELP = {
    "SUI": ("File {state} quarterly unemployment report", "Report each employee's wages for the quarter and pay state unemployment insurance."),
    "SUI_EE": ("File {state} quarterly unemployment report", "Alaska employees also pay unemployment insurance; it's reported with the employer share."),
    "MBT": ("File Nevada Modified Business Tax", "1.17% on quarterly wages over $50,000; employer-paid health benefits are deductible."),
    "PFML": ("File Washington Paid Leave and WA Cares report", "Paid Family and Medical Leave premiums and WA Cares long-term care premiums go on the same quarterly report."),
    "LNI": ("File Washington L&I quarterly report", "Workers' compensation premiums based on employee hours."),
}


def explain(kind: str, period_label: str = "", jurisdiction: str = "US") -> tuple[str, str]:
    """(short title, one-sentence plain explanation)."""
    n = period_label.rsplit("-", 1)[-1] if "-" in period_label else ""
    q = n.removeprefix("Q")
    if kind in HELP:
        title, text = HELP[kind]
        return title.format(q=q, n=n), text
    suffix = kind.split("_", 1)[1] if "_" in kind else kind
    if suffix in STATE_HELP:
        title, text = STATE_HELP[suffix]
        return title.format(state=jurisdiction), text
    return kind, ""
