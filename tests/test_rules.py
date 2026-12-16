import datetime as dt
import itertools
from decimal import Decimal

import pytest

from cpa_tax.money import D
from cpa_tax.tax_rules.loader import RuleNotFound, default_rulebook

book = default_rulebook()


def test_every_version_has_a_citation():
    for rule in book.rules.values():
        for v in rule.versions:
            assert v.citations, f"{rule.code} {v.effective_from}"


def test_launch_states_loaded():
    assert {"US", "AK", "FL", "NH", "NV", "SD", "TN", "TX", "WA", "WY"} <= book.jurisdictions()


def test_effective_date_lookup():
    assert book.get("SS", dt.date(2026, 12, 31)).params["wage_base"] == 184500
    assert book.get("SS", dt.date(2027, 1, 1)).params["wage_base"] == 192300
    with pytest.raises(RuleNotFound):
        book.get("SS", dt.date(2025, 12, 31))


def test_pfml_wage_base_follows_social_security():
    assert book.get("WA_PFML", dt.date(2027, 6, 1)).params["wage_base"] == 192300


# Last-row column C values read directly from Pub 15-T.
PUBLISHED_LAST_C = {
    (2026, "standard", "mfj"): "206583.50", (2026, "standard", "single"): "192979.25",
    (2026, "standard", "hoh"): "191171.00", (2026, "checkbox", "mfj"): "103291.75",
    (2026, "checkbox", "single"): "96489.63", (2026, "checkbox", "hoh"): "95585.50",
    (2027, "standard", "mfj"): "213290.50", (2027, "standard", "single"): "199237.75",
    (2027, "standard", "hoh"): "197360.00", (2027, "checkbox", "mfj"): "106645.25",
    (2027, "checkbox", "single"): "99618.88", (2027, "checkbox", "hoh"): "98680.00",
}


@pytest.mark.parametrize("key", PUBLISHED_LAST_C)
def test_fit_schedules_are_internally_consistent(key):
    """Each row's C must equal the previous C plus the previous bracket at its
    rate. The IRS computes C from unrounded thresholds, so allow 50 cents."""
    year, kind, status = key
    rows = book.get("FIT", dt.date(year, 6, 1)).params["schedules"][kind][status]
    assert D(rows[-1][1]) == D(PUBLISHED_LAST_C[key])
    for prev, row in itertools.pairwise(rows):
        expected = D(prev[1]) + (D(row[0]) - D(prev[0])) * D(prev[2])
        assert abs(D(row[1]) - expected) <= Decimal("0.50"), (key, row)
