"""quality-report command line: one subcommand per task."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from quality_report import feedback, mutation, ratchet, store
from quality_report import report as report_run
from quality_report.ci import resolve_context
from quality_report.tools import run_subcommand, warn

BASELINE_SCHEMA = 1


def _load_json(path: str) -> dict:
    return json.loads(Path(path).read_text())


def _load_baseline_arg(path: str) -> tuple[dict | None, int | None]:
    """(baseline, None), or (None, exit code) when the file is unreadable or has the wrong schema."""
    if not Path(path).is_file():
        return None, None
    try:
        baseline = _load_json(path)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read baseline {path}: {exc}", file=sys.stderr)
        return None, 2
    if baseline.get("schema") != BASELINE_SCHEMA:
        print(
            f"error: unsupported baseline schema {baseline.get('schema')!r} "
            f"(expected {BASELINE_SCHEMA})",
            file=sys.stderr,
        )
        return None, 2
    return baseline, None


def _print_outcome(outcome: dict) -> None:
    for v in outcome["violations"]:
        print(
            f"{v['field']}: {v['current']} is worse than baseline {v['baseline']} "
            f"(tolerance {v['tolerance']})"
        )
    print(f"ratchet: {outcome['result']}")


def _cmd_ratchet(args: argparse.Namespace) -> int:
    try:
        report = _load_json(args.report)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read report {args.report}: {exc}", file=sys.stderr)
        return 2

    baseline, error = _load_baseline_arg(args.baseline)
    if error is not None:
        return error

    outcome = ratchet.check(report, baseline)
    _print_outcome(outcome)
    if (
        outcome["result"] == "pass"
        and report.get("branch") == "main"
        and ratchet.can_tighten(report, baseline)
    ):
        print(
            f"baseline can be tightened: quality-report baseline --from {args.report} "
            "> .quality-baseline.json"
        )
    if outcome["result"] == "fail":
        return 1
    if args.require_tight and baseline is not None:
        return _require_tight(report, baseline)
    return 0


def _require_tight(report: dict, baseline: dict) -> int:
    improved = ratchet.improvements(report, baseline)
    if not improved:
        return 0
    print("ratchet: the baseline is not tight; these metrics improved:")
    for i in improved:
        print(f"  {i['field']}: baseline {i['baseline']}, current {i['current']}")
    print(
        "Commit the JSON below as .quality-baseline.json in this same PR "
        "(copy the lines between the markers)."
    )
    print("----- BEGIN .quality-baseline.json -----")
    print(json.dumps(ratchet.tighten(report, baseline, datetime.now(UTC)), indent=2))
    print("----- END .quality-baseline.json -----")
    return 1


def _cmd_baseline(args: argparse.Namespace) -> int:
    try:
        report = _load_json(args.source)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read report {args.source}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(ratchet.make_baseline(report, datetime.now(UTC)), indent=2))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    config = Path(args.config) if args.config else None
    report_run.run_and_print(Path.cwd(), Path(args.out), config)
    return 0


def _cmd_store(args: argparse.Namespace) -> int:
    url = os.environ.get("QUALITY_DB_URL")
    if not url:
        print("error: QUALITY_DB_URL is not set", file=sys.stderr)
        return 2
    try:
        report = _load_json(args.report)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read report {args.report}: {exc}", file=sys.stderr)
        return 2
    try:
        with store.connect(url) as conn:
            inserted = store.insert_report(conn, report)
    except psycopg.Error as exc:
        print(f"error: database error: {_db_error(exc)}", file=sys.stderr)
        return 1
    print("stored" if inserted else "already stored")
    return 0


def _db_error(exc: psycopg.Error) -> str:
    # libpq echoes fragments of a malformed connection string (password included),
    # so never print its message: only the exception class and SQLSTATE.
    return type(exc).__name__ + (f" (sqlstate {exc.sqlstate})" if exc.sqlstate else "")


def _relative_to_cwd(path: Path) -> Path:
    """`path` relative to the working directory when it lies under it, else as given."""
    cwd = Path.cwd()
    absolute = Path(os.path.abspath(path))
    return absolute.relative_to(cwd) if absolute.is_relative_to(cwd) else path


def _load_mutation_part(path: Path, tool: str) -> mutation.Part:
    try:
        return mutation.load_part(path, tool)
    except OSError:
        # Name the path only: the OS message is not needed and the file is never echoed.
        raise mutation.MutationParseError(f"cannot read {path}") from None


def _mutation_summary(files: list[Path], tool: str) -> dict:
    """The run's summary; raises MutationParseError for any unusable result file."""
    parts = [_load_mutation_part(_relative_to_cwd(path), tool) for path in files]
    ctx = resolve_context(os.environ, Path.cwd())
    return mutation.build_summary(
        parts,
        repo=ctx.repo,
        commit=ctx.commit,
        branch=ctx.branch,
        ci_system=ctx.ci_system,
        run_ref=None if ctx.run is None else str(ctx.run),
        ran_at=datetime.now(UTC),
    )


_NOT_STORED = "mutation score not stored"


def _store_mutation(summary: dict) -> None:
    """Insert the summary; every problem is a warning, never an exit code (M10)."""
    url = os.environ.get("QUALITY_DB_URL")
    if not url:
        warn(f"{_NOT_STORED}: QUALITY_DB_URL is not set")
        return
    if summary["run_ref"] is None:
        warn(f"{_NOT_STORED}: no run reference (CI_PIPELINE_NUMBER or QUALITY_RUN)")
        return
    try:
        with store.connect(url) as conn:
            inserted = store.insert_mutation_run(conn, summary)
    except psycopg.Error as exc:
        warn(f"{_NOT_STORED}: {_db_error(exc)}")
        return
    except (ValueError, OSError) as exc:
        # Their messages may echo the URL or a summary value: class only.
        warn(f"{_NOT_STORED}: {type(exc).__name__}")
        return
    print("stored" if inserted else "already stored", file=sys.stderr)


def _cmd_mutation(args: argparse.Namespace) -> int:
    """Print the JSON summary; exit 2 for no result file, 1 for an unparseable one."""
    files = mutation.find_result_files([Path(p) for p in args.paths])
    if not files:
        print(
            f"error: no mutation result file found in {', '.join(args.paths)}",
            file=sys.stderr,
        )
        return 2
    try:
        summary = _mutation_summary(files, args.tool)
    except mutation.MutationParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    if args.store:
        _store_mutation(summary)
    return 0


def _cmd_feedback(args: argparse.Namespace) -> int:
    """Advisory: print markdown for the report; always returns 0."""
    try:
        report = _load_json(args.report)
    except (OSError, ValueError) as exc:
        print(
            f"quality-report: cannot read report {args.report}: {exc}", file=sys.stderr
        )
        return 0
    details = None
    if Path(args.details).is_file():
        try:
            details = _load_json(args.details)
        except (OSError, ValueError) as exc:
            print(
                f"quality-report: cannot read details {args.details}: {exc}",
                file=sys.stderr,
            )
    changed = feedback.changed_files(Path.cwd(), args.base) if args.base else None
    print(feedback.render_feedback(report, details, changed, args.max), end="")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quality-report")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ratchet", help="fail if the report is worse than the baseline")
    p.add_argument("--baseline", required=True)
    p.add_argument("--report", required=True)
    p.add_argument(
        "--require-tight",
        action="store_true",
        help="also fail when a metric improved, printing the tightened baseline",
    )
    p.set_defaults(func=_cmd_ratchet)

    p = sub.add_parser("baseline", help="print a baseline from a report")
    p.add_argument("--from", dest="source", required=True, metavar="PATH")
    p.set_defaults(func=_cmd_baseline)

    p = sub.add_parser("run", help="measure the current directory and write the report")
    p.add_argument("--config", metavar="PATH")
    p.add_argument("--out", required=True, metavar="PATH")
    p.set_defaults(func=_cmd_run)

    p = sub.add_parser("store", help="store a report in Postgres (QUALITY_DB_URL)")
    p.add_argument("report", metavar="PATH")
    p.set_defaults(func=_cmd_store)

    p = sub.add_parser("feedback", help="print the offenders of a change as markdown")
    p.add_argument("--report", default=".quality/report.json", metavar="PATH")
    p.add_argument("--details", default=".quality/details.json", metavar="PATH")
    p.add_argument("--base", metavar="REF")
    p.add_argument("--max", type=int, default=20, metavar="N")
    p.set_defaults(func=_cmd_feedback)

    p = sub.add_parser(
        "mutation", help="print a mutation-test run's score as JSON (--store: Postgres)"
    )
    p.add_argument("--tool", choices=("auto", *mutation.TOOLS), default="auto")
    p.add_argument(
        "--store",
        action="store_true",
        help="also insert it with QUALITY_DB_URL; a failure only warns",
    )
    p.add_argument("paths", nargs="+", metavar="PATH")
    p.set_defaults(func=_cmd_mutation)
    return parser


def main(argv: list[str] | None = None) -> int:
    return run_subcommand(_build_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
