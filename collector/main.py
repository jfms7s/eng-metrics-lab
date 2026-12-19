"""quality-collector: load quality- and mutation-report artifacts from GitHub into Postgres, and weekly hotspots."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import psycopg
import requests

from collector.github import (
    MUTATION_ARTIFACT,
    Artifact,
    BadReportError,
    CollectorError,
    default_branch,
    download_mutation_parts,
    download_report,
    list_report_artifacts,
    new_session,
)
from collector.hotspots import (
    HotspotError,
    RepoHotspots,
    clone,
    git_env,
    measure_repo,
    store_hotspots,
    week_of,
)
from collector.migrate import migrate
from quality_report.mutation import MutationParseError, build_summary
from quality_report.store import (
    connect,
    db_error,
    has_measurement,
    insert_mutation_run,
    insert_report,
    stored_mutation_refs,
)
from quality_report.tools import run_subcommand, warn

DEFAULT_LOOKBACK_DAYS = 3
MUTATION_LOOKBACK_DAYS = 14
CI_SYSTEM = "github"
# _guarded's outcome for any failure but a known content failure (transport, database, an
# unforeseen exception): counted as `failed` and, separately, as `errors`, the only failures
# that fail the mutation pass.
_ERRORED = "errored"


@dataclass
class CollectStats:
    inserted: int = 0
    skipped: int = 0
    rejected: int = 0
    failed: int = 0
    errors: int = 0  # of `failed`: all but known content failures

    def fails_run(self) -> bool:
        """Any failed quality-report artifact makes the run exit 1."""
        return self.failed > 0


@dataclass
class MutationStats:
    inserted: int = 0
    skipped: int = 0
    ignored: int = 0
    rejected: int = 0
    failed: int = 0
    errors: int = 0  # of `failed`: all but known content failures

    def fails_run(self) -> bool:
        """Every failure but a known content failure makes the run exit 1.

        A content failure (BadReportError or MutationParseError: unparseable, nothing scored,
        no result file, over a size cap) recurs every night for the artifact's 14 days;
        failing the run on it would keep the CronJob's no-recent-success alert firing for two
        weeks. It still counts and warns. Transport and database failures and unforeseen
        exceptions (bugs) still exit 1.
        """
        return self.errors > 0


def _count(stats: CollectStats | MutationStats, outcome: str) -> None:
    """Add one to the stats field `outcome` names; an error is also a failure."""
    if outcome == _ERRORED:
        stats.errors += 1
        outcome = "failed"
    setattr(stats, outcome, getattr(stats, outcome) + 1)


class _Rejected(Exception):
    """An artifact that must not be stored; the reason is safe to log."""


def _check_trusted(repo: str, artifact: Artifact, report: dict | None = None) -> None:
    """Artifact contents and origin are untrusted input: raise _Rejected unless they match `repo`."""
    if not artifact.from_trusted_repo:
        raise _Rejected("produced by a fork")
    if report is None:
        return
    if report.get("repo") != repo:
        raise _Rejected("report names a different repository")
    if report.get("commit") != artifact.head_sha:
        raise _Rejected("report commit differs from the run's commit")
    if not has_measurement(report):
        # A run on an empty checkout (a failed clone): its row would be all nulls.
        raise _Rejected("report has no measured metric")


def _store_artifact(conn, session, owner: str, repo: str, artifact: Artifact) -> bool:
    """Vet, download, re-vet and insert one artifact; True if it was newly stored."""
    _check_trusted(repo, artifact)
    report = download_report(session, owner, repo, artifact.id)
    _check_trusted(repo, artifact, report)
    return insert_report(conn, report)


def _request_failure(exc: Exception) -> str:
    """Class (and HTTP status, if any) of `exc`; its message may carry a URL or payload fragment."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(exc).__name__ + (f", HTTP {status}" if status else "")


def _rejected(repo: str, artifact: Artifact, reason: _Rejected) -> str:
    # Fork artifacts recur every night, so a rejection is reported but never fails the run.
    warn(f"{repo}: artifact {artifact.id} rejected ({reason})")
    return "rejected"


def _guarded(conn, repo: str, artifact: Artifact, store: Callable[[], bool]) -> str:
    """Run `store` for one artifact; return the outcome to _count (a failure never escapes)."""
    try:
        stored = store()
    except _Rejected as exc:
        return _rejected(repo, artifact, exc)
    except psycopg.OperationalError:
        raise  # connection-level failure: fatal for the run, handled in _cmd_collect
    except psycopg.Error as exc:
        # A report the database rejects (bad value, constraint) must not poison the run.
        conn.rollback()
        warn(f"{repo}: artifact {artifact.id} failed ({db_error(exc)})")
        return _ERRORED
    except (BadReportError, MutationParseError) as exc:
        # The collector and the parser write these messages and never put content in them.
        warn(f"{repo}: artifact {artifact.id} failed ({type(exc).__name__}: {exc})")
        return "failed"  # a known content failure: never an exit 1 on the mutation path
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        warn(f"{repo}: artifact {artifact.id} failed ({_request_failure(exc)})")
        return _ERRORED
    except Exception as exc:  # noqa: BLE001 - deliberate per-artifact backstop
        # Anything unforeseen fails this artifact only, never the remaining repos.
        warn(f"{repo}: artifact {artifact.id} failed ({type(exc).__name__})")
        return _ERRORED
    return "inserted" if stored else "skipped"


def _collect_artifact(conn, session, owner: str, repo: str, artifact: Artifact) -> str:
    """Process one quality-report artifact; return the outcome to _count."""
    store = partial(_store_artifact, conn, session, owner, repo, artifact)
    return _guarded(conn, repo, artifact, store)


def _collect_repo(
    conn, session, owner: str, repo: str, since: datetime
) -> CollectStats:
    stats = CollectStats()
    for artifact in list_report_artifacts(session, owner, repo, since):
        _count(stats, _collect_artifact(conn, session, owner, repo, artifact))
    return stats


def collect(
    conn, session, owner: str, repos: list[str], since: datetime
) -> CollectStats:
    """Load every recent report of `repos`; a CollectorError from GitHub propagates."""
    total = CollectStats()
    for repo in repos:
        stats = _collect_repo(conn, session, owner, repo, since)
        print(
            f"{repo} inserted={stats.inserted} skipped={stats.skipped} "
            f"rejected={stats.rejected} failed={stats.failed}"
        )
        total.inserted += stats.inserted
        total.skipped += stats.skipped
        total.rejected += stats.rejected
        total.failed += stats.failed
    return total


def _store_mutation(conn, session, owner: str, repo: str, artifact: Artifact) -> bool:
    """Download, summarise and insert one vetted mutation-report artifact."""
    parts = download_mutation_parts(session, owner, repo, artifact.id)
    summary = build_summary(
        parts,
        repo=repo,
        commit=artifact.head_sha,
        branch=artifact.head_branch,
        ci_system=CI_SYSTEM,
        run_ref=str(artifact.id),
        ran_at=artifact.created_at,
    )
    return insert_mutation_run(conn, summary)


def _mutation_gate(
    repo: str, artifact: Artifact, branch: str, known: set[str]
) -> str | None:
    """The outcome of an artifact that is not downloaded, or None to download it (M4, M5).

    The fork check comes first, so a fork PR whose branch is called `main` is rejected; any
    other branch is ignored silently, since PR uploads recur every night.
    """
    try:
        _check_trusted(repo, artifact)
    except _Rejected as exc:
        return _rejected(repo, artifact, exc)
    if artifact.head_branch != branch:
        return "ignored"
    if str(artifact.id) in known:
        return "skipped"
    return None


def _known_refs(conn, repo: str) -> set[str] | None:
    """The run_refs already stored for `repo`, or None if the database refused (warned).

    A lost connection still ends the run, as in _guarded; anything else (a table missing
    before the migration) fails this repo only.
    """
    try:
        refs = stored_mutation_refs(conn, repo, CI_SYSTEM)
        # End the SELECT's transaction: the downloads that follow can take minutes.
        conn.commit()
    except psycopg.OperationalError:
        raise
    except psycopg.Error as exc:
        conn.rollback()
        warn(f"{repo}: stored mutation runs not readable ({db_error(exc)})")
        return None
    return refs


def collect_mutations(
    conn, session, owner: str, repo: str, since: datetime
) -> MutationStats:
    """Store each recent default-branch mutation score of `repo`; a CollectorError propagates."""
    branch = default_branch(session, owner, repo)
    known = _known_refs(conn, repo)
    stats = MutationStats()
    if known is None:
        _count(stats, _ERRORED)
    else:
        for artifact in list_report_artifacts(
            session, owner, repo, since, name=MUTATION_ARTIFACT
        ):
            outcome = _mutation_gate(repo, artifact, branch, known) or _guarded(
                conn,
                repo,
                artifact,
                partial(_store_mutation, conn, session, owner, repo, artifact),
            )
            _count(stats, outcome)
    print(
        f"{repo} mutation inserted={stats.inserted} skipped={stats.skipped} "
        f"ignored={stats.ignored} rejected={stats.rejected} failed={stats.failed}"
    )
    return stats


def _collect_each(
    repos: Iterable[str], collect_one: Callable[[str], CollectStats | MutationStats]
) -> int:
    """Collect each repo in turn; 1 if any repo's stats fail the run or GitHub refused one."""
    exit_code = 0
    for repo in repos:
        try:
            stats = collect_one(repo)
        except CollectorError as exc:
            print(f"error: {exc}", file=sys.stderr)
            exit_code = 1
            continue
        if stats.fails_run():
            exit_code = 1
    return exit_code


def _missing(names: list[str]) -> str | None:
    return next((n for n in names if not os.environ.get(n)), None)


def _cmd_collect(_args: argparse.Namespace) -> int:
    missing = _missing(
        [
            "QUALITY_COLLECTOR_URL",
            "GITHUB_TOKEN",
            "QUALITY_GITHUB_OWNER",
            "QUALITY_GITHUB_REPOS",
        ]
    )
    if missing:
        print(f"error: {missing} is not set", file=sys.stderr)
        return 2
    repos = _repo_list("QUALITY_GITHUB_REPOS")
    if not repos:
        print("error: QUALITY_GITHUB_REPOS names no repositories", file=sys.stderr)
        return 2
    try:
        days = int(os.environ.get("QUALITY_LOOKBACK_DAYS") or DEFAULT_LOOKBACK_DAYS)
    except ValueError:
        print("error: QUALITY_LOOKBACK_DAYS must be an integer", file=sys.stderr)
        return 2
    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    mutation_since = now - timedelta(days=MUTATION_LOOKBACK_DAYS)
    mutation_repos = _repo_list("QUALITY_MUTATION_REPOS")  # optional (M1)
    owner = os.environ["QUALITY_GITHUB_OWNER"]
    session = new_session(os.environ["GITHUB_TOKEN"])

    try:
        with connect(os.environ["QUALITY_COLLECTOR_URL"]) as conn:
            quality = _collect_each(
                repos, lambda repo: collect(conn, session, owner, [repo], since)
            )
            mutation = _collect_each(
                mutation_repos,
                lambda repo: collect_mutations(
                    conn, session, owner, repo, mutation_since
                ),
            )
    except psycopg.Error as exc:
        print(f"error: database error: {db_error(exc)}", file=sys.stderr)
        return 1
    return max(quality, mutation)


def _repo_list(variable: str) -> list[str]:
    return [r.strip() for r in os.environ.get(variable, "").split(",") if r.strip()]


def _hotspots_line(repo: str, week, result: RepoHotspots) -> str:
    if not result.rows:
        fixes = "-"
    elif result.rows[0].fix_commits is None:
        fixes = "null"
    else:
        fixes = "counted"
    return (
        f"{repo} week={week} commits={result.commits} "
        f"files={len(result.rows)} fix_commits={fixes}"
    )


# Seconds to wait before reconnecting after a lost connection (e.g. a Postgres restart).
_RECONNECT_DELAY = 5


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except psycopg.Error:
        pass


def _store_reconnecting(url: str, conn, repo: str, week, rows):
    """Store `repo`'s rows; on a lost connection, reconnect once and retry.

    Returns the connection to keep using. store_hotspots replaces the week's rows in
    one transaction, so a retry never leaves half a week. A second connection-level
    failure propagates.
    """
    try:
        store_hotspots(conn, repo, week, rows)
        return conn
    except psycopg.OperationalError as exc:
        warn(f"{repo}: database connection lost ({db_error(exc)}); reconnecting")
    _close_quietly(conn)
    time.sleep(_RECONNECT_DELAY)
    conn = connect(url)
    try:
        store_hotspots(conn, repo, week, rows)
    except BaseException:
        _close_quietly(conn)
        raise
    return conn


def _cmd_hotspots(_args: argparse.Namespace) -> int:
    missing = _missing(
        [
            "QUALITY_COLLECTOR_URL",
            "GITHUB_TOKEN",
            "QUALITY_GITHUB_OWNER",
            "QUALITY_HOTSPOT_REPOS",
        ]
    )
    if missing:
        print(f"error: {missing} is not set", file=sys.stderr)
        return 2
    repos = _repo_list("QUALITY_HOTSPOT_REPOS")
    if not repos:
        print("error: QUALITY_HOTSPOT_REPOS names no repositories", file=sys.stderr)
        return 2
    owner = os.environ["QUALITY_GITHUB_OWNER"]
    env = git_env(os.environ["GITHUB_TOKEN"])
    week = week_of(datetime.now(UTC))

    url = os.environ["QUALITY_COLLECTOR_URL"]
    try:
        conn = connect(url)
    except psycopg.Error as exc:
        print(
            f"error: database error while connecting: {db_error(exc)}", file=sys.stderr
        )
        return 1
    exit_code = 0
    try:
        for repo in repos:
            # One clone at a time, deleted before the next (node disk is tight).
            with tempfile.TemporaryDirectory(prefix="hotspots-") as tmp:
                path = Path(tmp) / repo
                try:
                    clone(f"https://github.com/{owner}/{repo}.git", path, env)
                    result = measure_repo(path)
                except HotspotError as exc:
                    print(f"error: {repo}: {exc}", file=sys.stderr)
                    exit_code = 1
                    continue
            try:
                conn = _store_reconnecting(url, conn, repo, week, result.rows)
            except psycopg.OperationalError as exc:
                print(
                    f"error: database error while storing {repo}: {db_error(exc)}",
                    file=sys.stderr,
                )
                return 1
            except psycopg.Error as exc:
                print(f"error: {repo}: {db_error(exc)}", file=sys.stderr)
                exit_code = 1
                continue
            print(_hotspots_line(repo, week, result))
    finally:
        _close_quietly(conn)
    return exit_code


def _cmd_migrate(_args: argparse.Namespace) -> int:
    missing = _missing(
        [
            "QUALITY_ADMIN_URL",
            "QUALITY_WRITER_PASSWORD",
            "QUALITY_COLLECTOR_PASSWORD",
            "QUALITY_GRAFANA_PASSWORD",
        ]
    )
    if missing:
        print(f"error: {missing} is not set", file=sys.stderr)
        return 2
    passwords = {
        "writer": os.environ["QUALITY_WRITER_PASSWORD"],
        "collector": os.environ["QUALITY_COLLECTOR_PASSWORD"],
        "grafana": os.environ["QUALITY_GRAFANA_PASSWORD"],
    }
    try:
        migrate(os.environ["QUALITY_ADMIN_URL"], passwords)
    except psycopg.Error as exc:
        print(f"error: database error: {db_error(exc)}", file=sys.stderr)
        return 1
    print("migrated")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quality-collector")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "collect", help="load recent quality- and mutation-report artifacts"
    ).set_defaults(func=_cmd_collect)
    sub.add_parser(
        "hotspots", help="store this week's churn × complexity per file"
    ).set_defaults(func=_cmd_hotspots)
    sub.add_parser("migrate", help="create the schema and roles").set_defaults(
        func=_cmd_migrate
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    return run_subcommand(_build_parser(), argv)


if __name__ == "__main__":
    sys.exit(main())
