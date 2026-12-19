"""Flatten a schema-1 report into a quality_reports row and insert it."""

from __future__ import annotations

import psycopg
from psycopg.types.json import Jsonb

CONNECT_TIMEOUT = 10
_JSON_COLUMNS = (
    "dead_by_kind",
    "cc_over_by",
    "cog_over_by",
    "ratchet_violations",
    "raw",
)

_COLUMNS = (
    "repo",
    "commit",
    "branch",
    "generated_at",
    "ci_system",
    "dup_percent",
    "dup_lines",
    "dup_clones",
    "dead_total",
    "dead_by_kind",
    "cc_threshold",
    "cc_over",
    "cc_over_by",
    "cc_max",
    "cc_p95",
    "cc_avg",
    "nloc",
    "functions",
    "cog_threshold",
    "cog_over",
    "cog_over_by",
    "cog_max",
    "cog_p95",
    "cog_avg",
    "cov_lines",
    "cov_branches",
    "crap_over",
    "crap_max",
    "ratchet_result",
    "ratchet_violations",
    "raw",
)

# The report sections that hold a measurement. `ci`, `ratchet` and the identity keys are
# filled even when nothing was measured.
MEASURED_SECTIONS = (
    "size",
    "duplication",
    "dead_code",
    "complexity",
    "cognitive",
    "coverage",
    "test_gap",
)

# Top-level report keys report_row reads as objects; each must be a JSON object or null.
SECTIONS = (
    "ci",
    "size",
    "duplication",
    "dead_code",
    "complexity",
    "cognitive",
    "coverage",
    "test_gap",
    "ratchet",
)

_INSERT = (
    f"INSERT INTO quality_reports ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(f'%({c})s' for c in _COLUMNS)}) "
    "ON CONFLICT (repo, commit, branch) DO NOTHING"
)


def report_row(report: dict) -> dict[str, object]:
    dup = report.get("duplication") or {}
    dead = report.get("dead_code") or {}
    cx = report.get("complexity") or {}
    cog = report.get("cognitive") or {}
    cov = report.get("coverage") or {}
    gap = report.get("test_gap") or {}
    size = report.get("size") or {}
    ratchet = report.get("ratchet") or {}
    return {
        "repo": report["repo"],
        "commit": report["commit"],
        "branch": report["branch"],
        "generated_at": report["generated_at"],
        "ci_system": report["ci"]["system"],
        "dup_percent": dup.get("percent"),
        "dup_lines": dup.get("duplicated_lines"),
        "dup_clones": dup.get("clones"),
        "dead_total": dead.get("total"),
        "dead_by_kind": dead.get("by_kind"),
        "cc_threshold": cx.get("threshold"),
        "cc_over": cx.get("functions_over_threshold"),
        "cc_over_by": cx.get("over"),
        "cc_max": cx.get("max"),
        "cc_p95": cx.get("p95"),
        "cc_avg": cx.get("avg"),
        "nloc": size.get("nloc"),
        "functions": size.get("functions"),
        "cog_threshold": cog.get("threshold"),
        "cog_over": cog.get("functions_over_threshold"),
        "cog_over_by": cog.get("over"),
        "cog_max": cog.get("max"),
        "cog_p95": cog.get("p95"),
        "cog_avg": cog.get("avg"),
        "cov_lines": cov.get("lines_percent"),
        "cov_branches": cov.get("branches_percent"),
        "crap_over": gap.get("functions_over_threshold"),
        "crap_max": gap.get("max"),
        "ratchet_result": ratchet.get("result"),
        "ratchet_violations": ratchet.get("violations"),
        "raw": report,
    }


def has_measurement(report: dict) -> bool:
    """True if the report measured anything; False when every measured section is null.

    An empty checkout (a failed clone) produces such a report. Stored, it is a row of
    null metrics on the dashboard, so neither `quality-report store` nor the collector
    stores it.
    """
    return any(report.get(section) for section in MEASURED_SECTIONS)


def db_error(exc: psycopg.Error) -> str:
    """A database error for a message: class and SQLSTATE only.

    libpq echoes fragments of a malformed connection string (password included), so the
    error's own message is never printed.
    """
    return type(exc).__name__ + (f" (sqlstate {exc.sqlstate})" if exc.sqlstate else "")


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT)


def insert_report(conn: psycopg.Connection, report: dict) -> bool:
    """Insert the report; True if stored, False if (repo, commit, branch) already existed."""
    params = {
        key: Jsonb(value) if key in _JSON_COLUMNS and value is not None else value
        for key, value in report_row(report).items()
    }
    cur = conn.execute(_INSERT, params)
    conn.commit()
    return cur.rowcount == 1


_MUTATION_COLUMNS = (
    "repo",
    "ci_system",
    "run_ref",
    "commit",
    "branch",
    "ran_at",
    "tool",
    "caught",
    "timeout",
    "missed",
    "no_coverage",
    "excluded",
    "total",
    "score",
)

_INSERT_MUTATION = (
    f"INSERT INTO mutation_runs ({', '.join(_MUTATION_COLUMNS)}, parts, raw) "
    f"VALUES ({', '.join(f'%({c})s' for c in _MUTATION_COLUMNS)}, %(parts)s, %(raw)s) "
    "ON CONFLICT (repo, ci_system, run_ref) DO NOTHING"
)


def mutation_row(summary: dict) -> dict[str, object]:
    """A mutation_runs row from the CLI's JSON summary; `raw` is the whole summary."""
    row: dict[str, object] = {column: summary[column] for column in _MUTATION_COLUMNS}
    return row | {"parts": summary["parts"], "raw": summary}


def insert_mutation_run(conn: psycopg.Connection, summary: dict) -> bool:
    """Insert the run; True if stored, False if (repo, ci_system, run_ref) already existed."""
    row = mutation_row(summary)
    params = row | {"parts": Jsonb(row["parts"]), "raw": Jsonb(row["raw"])}
    cur = conn.execute(_INSERT_MUTATION, params)
    conn.commit()
    return cur.rowcount == 1


def stored_mutation_refs(
    conn: psycopg.Connection, repo: str, ci_system: str
) -> set[str]:
    """The run_refs already stored for this repo and CI system."""
    cur = conn.execute(
        "SELECT run_ref FROM mutation_runs WHERE repo = %s AND ci_system = %s",
        (repo, ci_system),
    )
    return {run_ref for (run_ref,) in cur.fetchall()}
