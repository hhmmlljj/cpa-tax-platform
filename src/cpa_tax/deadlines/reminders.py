"""Reminder dispatch: 7 days and 1 day before each open deadline."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from cpa_tax.db.models import Client, Deadline, User

REMIND_DAYS_BEFORE = (7, 1)
log = logging.getLogger(__name__)


class Notifier(Protocol):
    def send(self, to: list[str], subject: str, body: str) -> None: ...


@dataclass
class OutboxNotifier:
    """Collects messages in memory (tests, dev). Swap for SMTP/SES in production."""

    sent: list[dict] = field(default_factory=list)

    def send(self, to: list[str], subject: str, body: str) -> None:
        self.sent.append({"to": to, "subject": subject, "body": body})
        log.info("reminder to %s: %s", to, subject)


def send_due_reminders(session: Session, today: dt.date, notifier: Notifier) -> int:
    count = 0
    q = select(Deadline).where(Deadline.status == "open", Deadline.due_date >= today)
    for d in session.scalars(q):
        days = (d.due_date - today).days
        if days not in REMIND_DAYS_BEFORE or days in (d.reminders_sent or []):
            continue
        client = session.get(Client, d.client_id)
        recipients = [
            u.email for u in session.scalars(select(User).where(User.firm_id == d.firm_id))
            if u.role in ("cpa_admin", "cpa_staff")
            or (u.role in ("business_owner", "accountant") and u.client_id == d.client_id)
        ]
        if not recipients:
            continue
        when = "tomorrow" if days == 1 else f"in {days} days"
        notifier.send(
            recipients,
            f"[{client.legal_name}] {d.kind} due {when} ({d.due_date.isoformat()})",
            f"{d.description}\nClient: {client.legal_name}\nDue: {d.due_date.isoformat()}",
        )
        d.reminders_sent = [*(d.reminders_sent or []), days]
        count += 1
    session.flush()
    return count
