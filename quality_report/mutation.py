"""Mutation-test results: count each tool's mutants and score them on one rule.

Score = (caught + timeout) / (caught + timeout + missed + no_coverage) x 100, rounded half up
to one decimal. Excluded mutants (ignored, unviable, ...) are counted but never scored. A
status outside a tool's table counts as excluded, with a warning, so a tool upgrade neither
breaks recording nor silently moves the score.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, astuple, dataclass, fields
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path, PurePath

from quality_report.tools import warn

TOOLS = ("stryker", "mutmut", "cargo-mutants", "gremlins")
# A result file is known by its basename (M2) ...
RESULT_FILES = {
    "mutation.json": "stryker",
    "mutmut-cicd-stats.json": "mutmut",
    "outcomes.json": "cargo-mutants",
    "gremlins.json": "gremlins",
}
# ... and never read under these: cargo-mutants' previous run, Stryker's sandbox copies,
# dependencies, git.
SKIPPED_DIRS = frozenset({"mutants.out.old", ".stryker-tmp", "node_modules", ".git"})
SUMMARY_SCHEMA = 1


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

CARGO_MUTANTS_STATUS = {
    "CaughtMutant": "caught",
    "Timeout": "timeout",
    "MissedMutant": "missed",
    "Unviable": "excluded",
}

GREMLINS_STATUS = {
    "KILLED": "caught",
    "TIMED OUT": "timeout",
    "LIVED": "missed",
    "NOT COVERED": "no_coverage",
    "NOT VIABLE": "excluded",
    "SKIPPED": "excluded",
}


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


def _list_field(data: object, key: str, what: str) -> list:
    value = _object(data, what).get(key)
    if not isinstance(value, list):
        raise MutationParseError(f"{what} has no {key!r} list")
    return value


def _str_field(data: object, key: str, what: str) -> str:
    value = _object(data, what).get(key)
    if not isinstance(value, str):
        raise MutationParseError(f"{what} has no string {key!r}")
    return value


def _mutants(file_entry: object) -> list:
    return _list_field(file_entry, "mutants", "a Stryker file entry")


def _stryker_status(mutant: object) -> str:
    return _str_field(mutant, "status", "a Stryker mutant")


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


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_count(value: object) -> bool:
    return _is_int(value) and value >= 0


def _mutmut_unlisted(total: object, listed: int) -> int:
    """Mutants in mutmut's `total` that no status key lists (not_checked, caught_by_type_check)."""
    return max(0, total - listed) if _is_int(total) else 0


def parse_mutmut(data: object) -> Counts:
    """Counts from mutmut's `mutmut-cicd-stats.json` (every status key is required).

    Mutants that mutmut's `total` counts beyond the listed statuses are excluded, so the
    totals agree; a missing or non-integer `total` adds nothing.
    """
    stats = _object(data, "the mutmut stats")
    missing = [key for key in MUTMUT_STATUS if key not in stats]
    if missing:
        raise MutationParseError(f"the mutmut stats lack {', '.join(missing)}")
    counted = {k: v for k, v in stats.items() if k not in _MUTMUT_NOT_COUNTS}
    if not all(_is_count(v) for v in counted.values()):
        raise MutationParseError(
            "the mutmut stats hold a count that is not a whole number"
        )
    counts = _tally(MUTMUT_STATUS, "mutmut", counted)
    return counts + Counts(excluded=_mutmut_unlisted(stats.get("total"), counts.total))


def _cargo_summaries(outcomes: list) -> Iterator[str]:
    """Each mutant's summary; the baseline (unmutated) run is not a mutant (M6)."""
    for outcome in outcomes:
        summary = _str_field(outcome, "summary", "a cargo-mutants outcome")
        if outcome.get("scenario") != "Baseline":
            yield summary


def parse_cargo_mutants(data: object) -> Counts:
    """Counts from cargo-mutants' `mutants.out/outcomes.json`."""
    outcomes = _list_field(data, "outcomes", "the cargo-mutants outcomes")
    summaries = Counter(_cargo_summaries(outcomes))
    return _tally(CARGO_MUTANTS_STATUS, "cargo-mutants", summaries)


def _gremlins_mutations(file_entry: object) -> list:
    return _list_field(file_entry, "mutations", "a Gremlins file entry")


def parse_gremlins(data: object) -> Counts:
    """Counts from Gremlins' JSON output; `files: null` means no mutant at all."""
    report = _object(data, "the Gremlins report")
    if "files" in report and report["files"] is None:
        return Counts()
    files = _list_field(report, "files", "the Gremlins report")
    statuses = Counter(
        _str_field(mutation, "status", "a Gremlins mutation")
        for entry in files
        for mutation in _gremlins_mutations(entry)
    )
    return _tally(GREMLINS_STATUS, "Gremlins", statuses)


def _looks_stryker(data: dict) -> bool:
    return "schemaVersion" in data and isinstance(data.get("files"), dict)


def _looks_mutmut(data: dict) -> bool:
    return _is_int(data.get("killed")) and _is_int(data.get("survived"))


def _looks_cargo_mutants(data: dict) -> bool:
    return isinstance(data.get("outcomes"), list) and "total_mutants" in data


def _looks_gremlins(data: dict) -> bool:
    files = data.get("files", "missing")
    return "test_efficacy" in data and (files is None or isinstance(files, list))


_SHAPES: tuple[tuple[str, Callable[[dict], bool]], ...] = (
    ("stryker", _looks_stryker),
    ("mutmut", _looks_mutmut),
    ("cargo-mutants", _looks_cargo_mutants),
    ("gremlins", _looks_gremlins),
)

_PARSERS: dict[str, Callable[[object], Counts]] = {
    "stryker": parse_stryker,
    "mutmut": parse_mutmut,
    "cargo-mutants": parse_cargo_mutants,
    "gremlins": parse_gremlins,
}


def detect_tool(data: object) -> str | None:
    """The tool whose result-file shape `data` has, or None."""
    if not isinstance(data, dict):
        return None
    return next((tool for tool, looks in _SHAPES if looks(data)), None)


def parse_result(data: object, tool: str = "auto") -> tuple[str, Counts]:
    """(tool, counts) for a decoded result file; `tool="auto"` detects the tool."""
    if tool == "auto":
        detected = detect_tool(data)
        if detected is None:
            raise MutationParseError("not a result file of a known mutation tool")
        tool = detected
    parser = _PARSERS.get(tool)
    if parser is None:
        raise MutationParseError(f"unknown mutation tool {repr(tool)[:40]}")
    return tool, parser(data)


@dataclass(frozen=True)
class Part:
    """One result file's counts."""

    path: str
    tool: str
    counts: Counts


def load_part(path: Path, tool: str = "auto") -> Part:
    """Read and parse one result file; every parse failure names the path."""
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, RecursionError):  # JSONDecodeError, UnicodeDecodeError
        raise MutationParseError(f"{path} is not valid JSON") from None
    try:
        tool, counts = parse_result(data, tool)
    except MutationParseError as exc:
        raise MutationParseError(f"{path}: {exc}") from None
    return Part(str(path), tool, counts)


def result_file_tool(path: PurePath) -> str | None:
    """The tool whose result file this is, by name; None under a skipped directory."""
    if SKIPPED_DIRS.intersection(path.parts):
        return None
    return RESULT_FILES.get(path.name)


def _result_names(tool: str) -> frozenset[str]:
    """The result-file names a directory is searched for: every tool's, or only `tool`'s."""
    return frozenset(
        name for name, owner in RESULT_FILES.items() if tool in ("auto", owner)
    )


def _walk(directory: Path, names: frozenset[str]) -> Iterator[Path]:
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS]
        yield from (Path(root, name) for name in files if name in names)


def find_result_files(paths: list[Path], tool: str = "auto") -> list[Path]:
    """Result files of `tool` under each directory, plus each existing file whatever its name.

    A path that is neither a directory nor a file warns, naming the path only.
    """
    names = _result_names(tool)
    found: set[Path] = set()
    for path in paths:
        if path.is_dir():
            found.update(_walk(path, names))
        elif path.is_file():
            found.add(path)
        else:
            warn(f"{path} not found")
    return sorted(found)


def _single_tool(parts: list[Part]) -> str:
    tools = sorted({part.tool for part in parts})
    if not tools:
        raise MutationParseError("no result file to summarise")
    if len(tools) > 1:
        raise MutationParseError(f"result files of several tools: {', '.join(tools)}")
    return tools[0]


def build_summary(
    parts: list[Part],
    *,
    repo: str,
    commit: str,
    branch: str,
    ci_system: str,
    run_ref: str | None,
    ran_at: datetime,
) -> dict:
    """The run's JSON summary: summed counts, score and per-file parts."""
    tool = _single_tool(parts)
    counts = sum((part.counts for part in parts), Counts())
    value = score(counts)
    if value is None:
        raise MutationParseError("no mutant was scored (none reported or all excluded)")
    return {
        "schema": SUMMARY_SCHEMA,
        "repo": repo,
        "commit": commit,
        "branch": branch,
        "ci_system": ci_system,
        "run_ref": run_ref,
        "ran_at": ran_at.astimezone(UTC).isoformat(),
        "tool": tool,
        **asdict(counts),
        "total": counts.total,
        "score": float(value),
        "parts": [{"path": part.path, **asdict(part.counts)} for part in parts],
    }
