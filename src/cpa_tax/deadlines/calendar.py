"""Filing and deposit due dates, with weekend and legal-holiday roll-forward.

Pure functions: given a year, a client's deposit schedule, pay dates and
states, return due dates. The service layer stores them as Deadline rows.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from functools import lru_cache


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    d = dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: dt.date) -> dt.date:
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


@lru_cache(maxsize=32)
def legal_holidays(year: int) -> frozenset[dt.date]:
    """Federal legal holidays (5 U.S.C. 6103) plus DC Emancipation Day,
    which IRS treats as a legal holiday for due dates (IRC 7503)."""
    mon, thu = 0, 3
    days = {
        _observed(dt.date(year, 1, 1)),
        _nth_weekday(year, 1, mon, 3),          # Martin Luther King Jr. Day
        _nth_weekday(year, 2, mon, 3),          # Washington's Birthday
        _observed(dt.date(year, 4, 16)),        # DC Emancipation Day
        _last_weekday(year, 5, mon),            # Memorial Day
        _observed(dt.date(year, 6, 19)),        # Juneteenth
        _observed(dt.date(year, 7, 4)),
        _nth_weekday(year, 9, mon, 1),          # Labor Day
        _nth_weekday(year, 10, mon, 2),         # Columbus Day
        _observed(dt.date(year, 11, 11)),       # Veterans Day
        _nth_weekday(year, 11, thu, 4),         # Thanksgiving
        _observed(dt.date(year, 12, 25)),
    }
    # New Year's Day of next year observed on Dec 31 when Jan 1 is a Saturday
    if dt.date(year + 1, 1, 1).weekday() == 5:
        days.add(dt.date(year, 12, 31))
    return frozenset(days)


def is_business_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in legal_holidays(d.year)


def roll_forward(d: dt.date) -> dt.date:
    while not is_business_day(d):
        d += dt.timedelta(days=1)
    return d


def last_day_of_month(year: int, month: int) -> dt.date:
    return dt.date(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1)


@dataclass(frozen=True)
class Due:
    kind: str
    jurisdiction: str
    period_label: str
    due_date: dt.date
    description: str


def _quarter_due(year: int, q: int) -> dt.date:
    """Last day of the month after the quarter."""
    m = 3 * q + 1
    return roll_forward(last_day_of_month(year + (m > 12), (m - 1) % 12 + 1))


def federal_filings(year: int) -> list[Due]:
    out = [
        Due("941", "US", f"{year}-Q{q}", _quarter_due(year, q), f"Form 941 for Q{q} {year}")
        for q in (1, 2, 3, 4)
    ]
    jan31 = roll_forward(dt.date(year + 1, 1, 31))
    out.append(Due("940", "US", str(year), jan31, f"Form 940 (FUTA) for {year}"))
    out.append(Due("W-2", "US", str(year), jan31, f"Furnish W-2s to employees and file W-2/W-3 with SSA for {year}"))
    return out


def federal_deposit_due(pay_date: dt.date, schedule: str) -> dt.date:
    """Form 941 tax deposit due date for wages paid on ``pay_date``.

    Monthly depositors: 15th of the following month. Semiweekly: paydays
    Wednesday-Friday deposit by the following Wednesday; Saturday-Tuesday
    by the following Friday (Pub 15 section 11).
    """
    if schedule == "monthly":
        y, m = (pay_date.year + 1, 1) if pay_date.month == 12 else (pay_date.year, pay_date.month + 1)
        return roll_forward(dt.date(y, m, 15))
    if schedule == "semiweekly":
        wd = pay_date.weekday()
        if wd in (2, 3, 4):     # Wed, Thu, Fri -> next Wednesday
            due = pay_date + dt.timedelta(days=(2 - wd) % 7 or 7)
        else:                   # Sat, Sun, Mon, Tue -> next Friday
            due = pay_date + dt.timedelta(days=(4 - wd) % 7 or 7)
        return roll_forward(due)
    raise ValueError(f"unknown deposit schedule {schedule}")


def federal_deposits(pay_dates: list[dt.date], schedule: str) -> list[Due]:
    if schedule == "monthly":
        months = sorted({(d.year, d.month) for d in pay_dates})
        return [
            Due("FED_DEPOSIT", "US", f"{y}-{m:02d}", federal_deposit_due(dt.date(y, m, 1), "monthly"),
                f"Deposit federal withholding and FICA for wages paid in {y}-{m:02d}")
            for y, m in months
        ]
    return [
        Due("FED_DEPOSIT", "US", f"{d.isoformat()} payday", federal_deposit_due(d, schedule),
            f"Deposit federal withholding and FICA for wages paid {d.isoformat()}")
        for d in sorted(set(pay_dates))
    ]


# State quarterly reports: launch states all fall due on the last day of the
# month after the quarter. Rule codes double as the report kinds.
STATE_QUARTERLY = {
    "AK": [("AK_SUI", "Alaska quarterly contribution report (employer and employee UI)")],
    "FL": [("FL_SUI", "Florida RT-6 reemployment tax report")],
    "NH": [("NH_SUI", "New Hampshire quarterly tax and wage report")],
    "NV": [("NV_SUI", "Nevada quarterly UI contribution report (NUCS-4072)"),
           ("NV_MBT", "Nevada Modified Business Tax return")],
    "SD": [("SD_SUI", "South Dakota quarterly contribution report")],
    "TN": [("TN_SUI", "Tennessee premium and wage report (LB-0456)")],
    "TX": [("TX_SUI", "Texas employer's quarterly report (C-3)")],
    "WA": [("WA_SUI", "Washington ESD quarterly UI report"),
           ("WA_PFML", "Washington Paid Leave and WA Cares quarterly report"),
           ("WA_LNI", "Washington L&I quarterly report")],
    "WY": [("WY_SUI", "Wyoming quarterly wage and contribution report")],
}


def state_filings(state: str, year: int) -> list[Due]:
    return [
        Due(kind, state, f"{year}-Q{q}", _quarter_due(year, q), f"{desc}, Q{q} {year}")
        for kind, desc in STATE_QUARTERLY.get(state, [])
        for q in (1, 2, 3, 4)
    ]


def new_hire_report_due(hire_date: dt.date) -> dt.date:
    """Federal floor: within 20 days of hire (42 U.S.C. 653a). Several states are stricter."""
    return roll_forward(hire_date + dt.timedelta(days=20))


# ---------- small-business owner and entity deadlines ----------

def estimated_tax_due_dates(year: int) -> list[dt.date]:
    """Individual estimated tax (Form 1040-ES): Apr 15, Jun 15, Sep 15, Jan 15."""
    return [roll_forward(d) for d in (
        dt.date(year, 4, 15), dt.date(year, 6, 15), dt.date(year, 9, 15), dt.date(year + 1, 1, 15))]


def _fifteenth_after(year: int, fye_month: int, months_after: int) -> dt.date:
    m = fye_month + months_after
    y = year + (m - 1) // 12
    return roll_forward(dt.date(y, (m - 1) % 12 + 1, 15))


ENTITY_RETURNS = {
    # entity type: (form, months after year end, plain description)
    "sole_prop": ("1040 Schedule C", 4, "Owner's personal return with Schedule C for the business"),
    "single_member_llc": ("1040 Schedule C", 4, "Owner's personal return with Schedule C for the LLC"),
    "partnership": ("1065", 3, "Partnership return; give each partner a Schedule K-1"),
    "s_corp": ("1120-S", 3, "S corporation return; give each shareholder a Schedule K-1"),
    "c_corp": ("1120", 4, "Corporation income tax return"),
}


def business_filings(entity_type: str, year: int, fye_month: int = 12) -> list[Due]:
    """Income tax return and estimated tax deadlines for the tax year ending in ``year``."""
    form, months, desc = ENTITY_RETURNS[entity_type]
    if entity_type in ("sole_prop", "single_member_llc"):
        fye_month = 12   # individuals file on the calendar year
    out = [Due(form.split()[0] if form.startswith("1040") else form, "US", str(year),
               _fifteenth_after(year, fye_month, months), f"{desc} ({form}) for {year}")]
    if entity_type == "c_corp":
        start = fye_month - 11   # first month of the tax year, possibly in the prior calendar year
        for n, offset in enumerate((3, 5, 8, 11), start=1):
            out.append(Due("1120-W", "US", f"{year}-{n}", _fifteenth_after(year - (start < 1), (start - 1) % 12 + 1, offset),
                           f"Corporate estimated tax installment {n} for {year}"))
    else:
        for n, due in enumerate(estimated_tax_due_dates(year), start=1):
            out.append(Due("1040-ES", "US", f"{year}-{n}", due, f"Owner's estimated tax payment {n} of 4 for {year}"))
    return out


def information_returns(year: int, backup_withholding: bool = False) -> list[Due]:
    jan31 = roll_forward(dt.date(year + 1, 1, 31))
    out = [Due("1099-NEC", "US", str(year), jan31,
               f"Furnish Form 1099-NEC to contractors and file with the IRS for {year}")]
    if backup_withholding:
        out.append(Due("945", "US", str(year), jan31, f"Form 945 for backup withholding in {year}"))
    return out
