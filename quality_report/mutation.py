"""Mutation-test results: count each tool's mutants and score them on one rule.

Score = (caught + timeout) / (caught + timeout + missed + no_coverage) x 100, rounded half up
to one decimal. Excluded mutants (ignored, unviable, ...) are counted but never scored. A
status outside a tool's table counts as excluded, with a warning, so a tool upgrade neither
breaks recording nor silently moves the score.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import astuple, dataclass, fields
from decimal import ROUND_HALF_UP, Decimal

from quality_report.tools import warn


class MutationParseError(ValueError):
    """A result file has the wrong shape. Messages name a path or the shape, never content."""


@dataclass(frozen=True)
class Counts:
    caught: int = 0
    timeout: int = 0
    missed: int = 0
    no_coverage: int = 0
    excluded: int = 0

    def __add__(self, other: Counts) -> Counts:
        return Counts(*(a + b for a, b in zip(astuple(self), astuple(other))))

    @property
    def total(self) -> int:
        """Every mutant the tool reported, excluded ones included."""
        return sum(astuple(self))


_FIELDS = tuple(f.name for f in fields(Counts))
_ONE_DECIMAL = Decimal("0.1")

STRYKER_STATUS = {
    "Killed": "caught",
    "Timeout": "timeout",
    "Survived": "missed",
    "NoCoverage": "no_coverage",
    "Ignored": "excluded",
    "CompileError": "excluded",
    "RuntimeError": "excluded",
}

MUTMUT_STATUS = {
    "killed": "caught",
    "suspicious": "caught",
    "segfault": "caught",
    "timeout": "timeout",
    "survived": "missed",
    "no_tests": "no_coverage",
    "skipped": "excluded",
}
# Keys of mutmut-cicd-stats.json that are not a status count.
_MUTMUT_NOT_COUNTS = frozenset({"total", "check_was_interrupted_by_user"})


def score(counts: Counts) -> Decimal | None:
    """The mutation score in percent, or None when no mutant was scored."""
    scored = counts.caught + counts.timeout + counts.missed + counts.no_coverage
    if scored == 0:
        return None
    percent = Decimal(100 * (counts.caught + counts.timeout)) / Decimal(scored)
    return percent.quantize(_ONE_DECIMAL, rounding=ROUND_HALF_UP)


def _field(table: Mapping[str, str], tool: str, status: str) -> str:
    field = table.get(status)
    if field is None:
        warn(f"{tool}: unknown mutant status {repr(status)[:40]} counted as excluded")
        return "excluded"
    return field


def _tally(table: Mapping[str, str], tool: str, counted: Mapping[str, int]) -> Counts:
    """Sum per-status counts into Counts; each unknown status warns once."""
    totals = dict.fromkeys(_FIELDS, 0)
    for status, n in counted.items():
        totals[_field(table, tool, status)] += n
    return Counts(**totals)


def _object(data: object, what: str) -> dict:
    if not isinstance(data, dict):
        raise MutationParseError(f"{what} is not a JSON object")
    return data


def _mutants(file_entry: object) -> list:
    mutants = _object(file_entry, "a Stryker file entry").get("mutants")
    if not isinstance(mutants, list):
        raise MutationParseError("a Stryker file entry has no 'mutants' list")
    return mutants


def _stryker_status(mutant: object) -> str:
    status = _object(mutant, "a Stryker mutant").get("status")
    if not isinstance(status, str):
        raise MutationParseError("a Stryker mutant has no string 'status'")
    return status


def parse_stryker(data: object) -> Counts:
    """Counts from a Stryker mutation-testing-report-schema `mutation.json`."""
    files = _object(data, "the Stryker report").get("files")
    if not isinstance(files, dict):
        raise MutationParseError("the Stryker report has no 'files' object")
    statuses = Counter(
        _stryker_status(mutant)
        for entry in files.values()
        for mutant in _mutants(entry)
    )
    return _tally(STRYKER_STATUS, "Stryker", statuses)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_mutmut(data: object) -> Counts:
    """Counts from mutmut's `mutmut-cicd-stats.json` (every status key is required)."""
    stats = _object(data, "the mutmut stats")
    missing = [key for key in MUTMUT_STATUS if key not in stats]
    if missing:
        raise MutationParseError(f"the mutmut stats lack {', '.join(missing)}")
    counted = {k: v for k, v in stats.items() if k not in _MUTMUT_NOT_COUNTS}
    if not all(_is_count(v) for v in counted.values()):
        raise MutationParseError(
            "the mutmut stats hold a count that is not a whole number"
        )
    return _tally(MUTMUT_STATUS, "mutmut", counted)
