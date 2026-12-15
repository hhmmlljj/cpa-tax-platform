"""Effective-dated tax rule data layer.

Every rate, threshold and wage base lives in YAML under ``data/``. Each rule
has one or more versions keyed by ``effective_from``; a lookup on a pay date
returns the latest version on or before that date, together with the
citations that justify it. Calculation code reads parameters only through
this module and never hard-codes a tax number.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DATA_DIR = Path(__file__).parent / "data"


class RuleNotFound(LookupError):
    pass


@dataclass(frozen=True)
class Citation:
    title: str
    url: str


@dataclass(frozen=True)
class RuleVersion:
    effective_from: dt.date
    params: dict[str, Any]
    citations: tuple[Citation, ...]
    notes: str | None = None


@dataclass(frozen=True)
class TaxRule:
    jurisdiction: str          # "US" or a two-letter state code
    code: str                  # e.g. "FIT", "SS", "WA_PFML"
    name: str
    payer: str                 # employee | employer | both
    method: str                # how the engine computes it
    versions: tuple[RuleVersion, ...]
    rate_source: str = "rule"  # "client": the employer's own assigned rate overrides the default
    exemptible: bool = False   # an employee can hold an exemption from this rule

    def version_on(self, on: dt.date) -> RuleVersion:
        found = [v for v in self.versions if v.effective_from <= on]
        if not found:
            raise RuleNotFound(f"{self.code} has no version effective on {on}")
        return max(found, key=lambda v: v.effective_from)


@dataclass(frozen=True)
class ResolvedRule:
    """A rule version as applied on a date: what a pay stub line records."""

    rule: TaxRule
    version: RuleVersion
    params: dict[str, Any]

    @property
    def ref(self) -> str:
        return f"{self.rule.jurisdiction}/{self.rule.code}@{self.version.effective_from.isoformat()}"


@dataclass
class RuleBook:
    rules: dict[str, TaxRule] = field(default_factory=dict)

    def add(self, rule: TaxRule) -> None:
        if rule.code in self.rules:
            raise ValueError(f"duplicate rule code {rule.code}")
        self.rules[rule.code] = rule

    def get(self, code: str, on: dt.date) -> ResolvedRule:
        try:
            rule = self.rules[code]
        except KeyError:
            raise RuleNotFound(f"unknown rule {code}") from None
        version = rule.version_on(on)
        return ResolvedRule(rule, version, self._resolve_refs(version.params, on))

    def for_jurisdiction(self, jurisdiction: str) -> list[TaxRule]:
        return [r for r in self.rules.values() if r.jurisdiction == jurisdiction]

    def jurisdictions(self) -> set[str]:
        return {r.jurisdiction for r in self.rules.values()}

    def _resolve_refs(self, params: dict[str, Any], on: dt.date) -> dict[str, Any]:
        """Replace values like ``ref:US/SS/wage_base`` with the referenced
        parameter on the same date, so WA PFML follows the SS wage base."""
        out = {}
        for key, value in params.items():
            if isinstance(value, str) and value.startswith("ref:"):
                _, code, param = value[4:].split("/")
                value = self.get(code, on).params[param]
            out[key] = value
        return out


def _parse_rule(raw: dict[str, Any]) -> TaxRule:
    versions = []
    for v in raw["versions"]:
        eff = v["effective_from"]
        if isinstance(eff, str):
            eff = dt.date.fromisoformat(eff)
        cites = tuple(Citation(c["title"], c["url"]) for c in v.get("citations", []))
        if not cites:
            raise ValueError(f"{raw['code']} {eff}: every rule version needs a citation")
        versions.append(RuleVersion(eff, v.get("params", {}), cites, v.get("notes")))
    return TaxRule(
        jurisdiction=raw["jurisdiction"],
        code=raw["code"],
        name=raw["name"],
        payer=raw["payer"],
        method=raw["method"],
        versions=tuple(sorted(versions, key=lambda v: v.effective_from)),
        rate_source=raw.get("rate_source", "rule"),
        exemptible=raw.get("exemptible", False),
    )


def load_rulebook(data_dir: Path = DATA_DIR) -> RuleBook:
    book = RuleBook()
    for path in sorted(data_dir.rglob("*.yaml")):
        doc = yaml.safe_load(path.read_text())
        for raw in doc.get("rules", [doc] if "code" in doc else []):
            book.add(_parse_rule(raw))
    return book


@lru_cache(maxsize=1)
def default_rulebook() -> RuleBook:
    return load_rulebook()
