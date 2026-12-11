"""Count-based ratchet: a report may not be worse than the committed baseline."""

from __future__ import annotations

import sys
from datetime import UTC, datetime

from quality_report.testgap import CRAP_THRESHOLD

DUPLICATION_TOLERANCE = 0.1
COVERAGE_TOLERANCE = 0.1
_EPSILON = 1e-9

_COMPLEXITY_FIELD = "complexity.functions_over_threshold"


def _duplication_current(report: dict) -> float | None:
    dup = report.get("duplication")
    return None if dup is None else dup.get("percent")


def _dead_code_current(report: dict) -> int | None:
    dead = report.get("dead_code")
    return None if dead is None else dead.get("total")


def _over_current(block: dict | None, threshold: int | None, label: str) -> int | None:
    """Count at the *baseline's* threshold: the report's own count if thresholds match, else `over`."""
    if block is None or threshold is None:
        return None
    if block.get("threshold") == threshold:
        return block.get("functions_over_threshold")
    over = block.get("over") or {}
    key = str(threshold)
    if key not in over:
        print(
            f"ratchet: report has no {label} count at baseline threshold {key}; "
            f"skipping {label}",
            file=sys.stderr,
        )
        return None
    return over[key]


def _complexity_current(report: dict, baseline: dict) -> int | None:
    return _over_current(
        report.get("complexity"), baseline.get("complexity_threshold"), "complexity"
    )


def _cognitive_current(report: dict, baseline: dict) -> int | None:
    return _over_current(
        report.get("cognitive"), baseline.get("cognitive_threshold"), "cognitive"
    )


def _crap_current(report: dict, baseline: dict) -> int | None:
    block = report.get("test_gap")
    if block is None:
        return None
    threshold = baseline.get("crap_threshold")
    if threshold is not None and block.get("threshold") != threshold:
        print(
            f"ratchet: report CRAP threshold {block.get('threshold')} differs from "
            f"baseline threshold {threshold}; skipping CRAP",
            file=sys.stderr,
        )
        return None
    return block.get("functions_over_threshold")


def _coverage_current(report: dict) -> float | None:
    coverage = report.get("coverage")
    return None if coverage is None else coverage.get("lines_percent")


def _rows(
    report: dict, baseline: dict
) -> list[tuple[str, object, object, float, bool]]:
    """(field, baseline, current, tolerance, higher_is_worse), only where both are non-null."""
    rows = [
        (
            "duplication.percent",
            baseline.get("duplication_percent"),
            _duplication_current(report),
            DUPLICATION_TOLERANCE,
            True,
        ),
        (
            "dead_code.total",
            baseline.get("dead_code_total"),
            _dead_code_current(report),
            0,
            True,
        ),
        (
            _COMPLEXITY_FIELD,
            baseline.get("functions_over_threshold"),
            _complexity_current(report, baseline),
            0,
            True,
        ),
        (
            "cognitive.functions_over_threshold",
            baseline.get("cognitive_over_threshold"),
            _cognitive_current(report, baseline),
            0,
            True,
        ),
        (
            "test_gap.functions_over_threshold",
            baseline.get("crap_over_threshold"),
            _crap_current(report, baseline),
            0,
            True,
        ),
        (
            "coverage.lines_percent",
            baseline.get("coverage_lines_percent"),
            _coverage_current(report),
            COVERAGE_TOLERANCE,
            False,
        ),
    ]
    return [r for r in rows if r[1] is not None and r[2] is not None]


def _worse_by(base: float, cur: float, higher_is_worse: bool) -> float:
    """How much worse `cur` is than `base` in the row's own direction (negative = better)."""
    return cur - base if higher_is_worse else base - cur


def check(report: dict, baseline: dict | None) -> dict:
    if baseline is None:
        return {"result": "skipped", "baseline_commit": None, "violations": []}
    violations = [
        {"field": field, "baseline": base, "current": cur, "tolerance": tol}
        for field, base, cur, tol, higher_is_worse in _rows(report, baseline)
        if _worse_by(base, cur, higher_is_worse) > tol + _EPSILON
    ]
    return {
        "result": "fail" if violations else "pass",
        "baseline_commit": baseline.get("commit"),
        "violations": violations,
    }


def improvements(report: dict, baseline: dict) -> list[dict]:
    """Rows strictly better than the baseline beyond their tolerance."""
    return [
        {"field": field, "baseline": base, "current": cur}
        for field, base, cur, tol, higher_is_worse in _rows(report, baseline)
        if _worse_by(base, cur, higher_is_worse) < -tol - _EPSILON
    ]


def can_tighten(report: dict, baseline: dict) -> bool:
    """True when some metric present in both is strictly better than the baseline."""
    return bool(improvements(report, baseline))


def _field(section: dict | None, key: str):
    """`section[key]`, or None when the report lacks the whole section."""
    return None if section is None else section[key]


def make_baseline(report: dict, now: datetime) -> dict:
    duplication = report.get("duplication")
    dead_code = report.get("dead_code")
    complexity = report.get("complexity")
    cognitive = report.get("cognitive")
    coverage = report.get("coverage")
    test_gap = report.get("test_gap")
    return {
        "schema": 1,
        "recorded_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": report["commit"],
        "duplication_percent": _field(duplication, "percent"),
        "dead_code_total": _field(dead_code, "total"),
        "complexity_threshold": _field(complexity, "threshold"),
        "functions_over_threshold": _field(complexity, "functions_over_threshold"),
        "cognitive_threshold": _field(cognitive, "threshold"),
        "cognitive_over_threshold": _field(cognitive, "functions_over_threshold"),
        "coverage_lines_percent": _field(coverage, "lines_percent"),
        "crap_threshold": CRAP_THRESHOLD if test_gap is None else test_gap["threshold"],
        "crap_over_threshold": _field(test_gap, "functions_over_threshold"),
    }


# baseline key -> (threshold key guarding comparability or None, higher_is_worse)
_TIGHTEN_KEYS = {
    "duplication_percent": (None, True),
    "dead_code_total": (None, True),
    "functions_over_threshold": ("complexity_threshold", True),
    "cognitive_over_threshold": ("cognitive_threshold", True),
    "crap_over_threshold": ("crap_threshold", True),
    "coverage_lines_percent": (None, False),
}


def tighten(report: dict, baseline: dict, now: datetime) -> dict:
    """`make_baseline`, but no field looser than `baseline`: the better value of the two wins."""
    new = make_baseline(report, now)
    for key, (threshold_key, higher_is_worse) in _TIGHTEN_KEYS.items():
        old, cur = baseline.get(key), new.get(key)
        if old is None or cur is None:
            continue
        if threshold_key and baseline.get(threshold_key) != new.get(threshold_key):
            continue  # counts at different thresholds are not comparable
        new[key] = min(old, cur) if higher_is_worse else max(old, cur)
    return new
