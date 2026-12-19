"""Characterisation of the collector's per-artifact decisions: counters, order of checks and output."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
import requests
import responses

import collector.main as cmain
from collector.github import (
    Artifact,
    BadReportError,
    list_report_artifacts,
    new_session,
)
from collector.main import CollectStats, _collect_repo

OWNER, REPO = "jfms7s", "replica-sync"
LIST_URL = f"https://api.github.com/repos/{OWNER}/{REPO}/actions/artifacts"
WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def _art(id_=1, sha=None, repo_id=None, head_repo_id=None):
    return Artifact(id_, WHEN, False, "main", sha or f"c{id_}", repo_id, head_repo_id)


def _measured(commit: str) -> dict:
    """A report of REPO at `commit` with one measured section, so it is storable."""
    return {
        "repo": REPO,
        "commit": commit,
        "size": {"files": 1, "nloc": 1, "functions": 1},
    }


class _Rig:
    """Stubs the listing, download and insert seams of _collect_repo and records the calls."""

    def __init__(self, monkeypatch, artifacts):
        self.calls = []
        self.conn = _Conn()
        self.download = lambda artifact_id: _measured(f"c{artifact_id}")
        self.insert = lambda report: True
        monkeypatch.setattr(cmain, "list_report_artifacts", lambda *a: artifacts)

        def download(session, owner, repo, artifact_id):
            self.calls.append(("download", artifact_id))
            return self.download(artifact_id)

        def insert(conn, report):
            self.calls.append(("insert", report["commit"]))
            return self.insert(report)

        monkeypatch.setattr(cmain, "download_report", download)
        monkeypatch.setattr(cmain, "insert_report", insert)

    def run(self) -> CollectStats:
        return _collect_repo(self.conn, None, OWNER, REPO, WHEN)


class _Conn:
    rollbacks = 0

    def rollback(self):
        self.rollbacks += 1


def _counts(s):
    return (s.inserted, s.skipped, s.rejected, s.failed)


def _raiser(exc):
    def raise_it(*_args):
        raise exc

    return raise_it


def test_accepted_artifact_is_inserted_and_silent(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1, None, 5, 5)])
    assert _counts(rig.run()) == (1, 0, 0, 0)
    assert rig.calls == [("download", 1), ("insert", "c1")]
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_not_stored_counts_as_skipped(monkeypatch):
    rig = _Rig(monkeypatch, [_art()])
    rig.insert = lambda report: False
    assert _counts(rig.run()) == (0, 1, 0, 0)


def test_fork_is_rejected_before_download(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(7, repo_id=1, head_repo_id=2)])
    assert _counts(rig.run()) == (0, 0, 1, 0)
    assert rig.calls == []
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 7 rejected (produced by a fork)\n"
    )


def test_other_repository_is_rejected_after_download_before_insert(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(7)])
    rig.download = lambda i: {"repo": "victim", "commit": "c1"}
    assert _counts(rig.run()) == (0, 0, 1, 0)
    assert rig.calls == [("download", 7)]
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 7 rejected "
        "(report names a different repository)\n"
    )


def test_repository_is_checked_before_commit(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(7, sha="real")])
    rig.download = lambda i: {"repo": "victim", "commit": "forged"}
    rig.run()
    assert "different repository" in capsys.readouterr().err


def test_commit_mismatch_is_rejected_before_insert(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(7, sha="real")])
    rig.download = lambda i: {"repo": REPO, "commit": "forged"}
    assert _counts(rig.run()) == (0, 0, 1, 0)
    assert rig.calls == [("download", 7)]
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 7 rejected "
        "(report commit differs from the run's commit)\n"
    )


def test_report_without_repo_or_commit_is_rejected(monkeypatch):
    rig = _Rig(monkeypatch, [_art(sha="")])
    rig.download = lambda i: {}
    assert _counts(rig.run()) == (0, 0, 1, 0)


def test_operational_error_propagates(monkeypatch):
    rig = _Rig(monkeypatch, [_art(1), _art(2)])
    rig.insert = _raiser(psycopg.OperationalError("password=pw"))
    with pytest.raises(psycopg.OperationalError):
        rig.run()
    assert rig.calls == [("download", 1), ("insert", "c1")]
    assert rig.conn.rollbacks == 0


def test_database_error_rolls_back_and_logs_class_and_sqlstate(monkeypatch, capsys):
    class Rejected(psycopg.DataError):
        sqlstate = "22000"

    rig = _Rig(monkeypatch, [_art(1), _art(2)])
    rig.insert = _raiser(Rejected("secret postgresql://u:pw@h/db"))
    assert _counts(rig.run()) == (0, 0, 0, 2)
    assert rig.conn.rollbacks == 2
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed (Rejected (sqlstate 22000))\n"
        f"quality-report: warning: {REPO}: artifact 2 failed (Rejected (sqlstate 22000))\n"
    )


def test_database_error_without_sqlstate_logs_class_only(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1)])
    rig.insert = _raiser(psycopg.InterfaceError("pw"))
    assert _counts(rig.run()) == (0, 0, 0, 1)
    assert rig.conn.rollbacks == 1
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed (InterfaceError)\n"
    )


def test_bad_report_error_message_is_logged(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1)])
    rig.download = _raiser(BadReportError("report.json is not valid JSON"))
    assert _counts(rig.run()) == (0, 0, 0, 1)
    assert rig.conn.rollbacks == 0
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed "
        "(BadReportError: report.json is not valid JSON)\n"
    )


def test_http_error_logs_class_and_status_but_not_message(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1)])
    resp = requests.Response()
    resp.status_code = 500
    rig.download = _raiser(requests.HTTPError("https://x/?token=secret", response=resp))
    assert _counts(rig.run()) == (0, 0, 0, 1)
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed (HTTPError, HTTP 500)\n"
    )


@pytest.mark.parametrize(
    "exc",
    [requests.ConnectionError("secret"), ValueError("secret"), KeyError("secret")],
)
def test_request_and_value_errors_log_class_only(monkeypatch, capsys, exc):
    rig = _Rig(monkeypatch, [_art(1)])
    rig.download = _raiser(exc)
    assert _counts(rig.run()) == (0, 0, 0, 1)
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed ({type(exc).__name__})\n"
    )


def test_type_error_during_insert_is_failed_without_status(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1)])
    rig.insert = _raiser(TypeError("secret"))
    assert _counts(rig.run()) == (0, 0, 0, 1)
    assert capsys.readouterr().err.endswith("artifact 1 failed (TypeError)\n")


def test_unforeseen_error_fails_only_that_artifact(monkeypatch, capsys):
    rig = _Rig(monkeypatch, [_art(1), _art(2)])
    rig.download = lambda i: (
        (_ for _ in ()).throw(RuntimeError("secret")) if i == 1 else _measured("c2")
    )
    assert _counts(rig.run()) == (1, 0, 0, 1)
    assert capsys.readouterr().err == (
        f"quality-report: warning: {REPO}: artifact 1 failed (RuntimeError)\n"
    )


def test_mixed_outcomes_are_counted_in_listing_order(monkeypatch, capsys):
    arts = [_art(1, repo_id=1, head_repo_id=2), _art(2), _art(3), _art(4)]
    rig = _Rig(monkeypatch, arts)
    seen = []

    def insert(report):
        seen.append(report["commit"])
        return report["commit"] == "c2"

    rig.insert = insert

    def download(i):
        if i == 4:
            raise ValueError("x")
        return _measured(f"c{i}")

    rig.download = download
    assert _counts(rig.run()) == (1, 1, 1, 1)
    assert seen == ["c2", "c3"]
    err = capsys.readouterr().err.splitlines()
    assert [line.split("artifact ")[1].split(" ")[0] for line in err] == ["1", "4"]


# --- listing: window, expiry, pagination ---


def _raw(id_, age_days, expired=False):
    created = WHEN - timedelta(days=age_days)
    return {
        "id": id_,
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expired": expired,
        "workflow_run": {"head_branch": "main", "head_sha": f"c{id_}"},
    }


def _list_two_pages(page1):
    """List with `page1` as the first page and one artifact (7) on the second, since 3 days back."""
    responses.add(responses.GET, LIST_URL, json={"artifacts": page1})
    responses.add(responses.GET, LIST_URL, json={"artifacts": [_raw(7, 0.2)]})
    return list_report_artifacts(
        new_session("t"), OWNER, REPO, WHEN - timedelta(days=3)
    )


@responses.activate
def test_listing_keeps_boundary_and_drops_expired_and_older():
    responses.add(
        responses.GET,
        LIST_URL,
        json={
            "artifacts": [_raw(1, 0), _raw(2, 1, expired=True), _raw(3, 2), _raw(4, 3)]
        },
    )
    arts = list_report_artifacts(
        new_session("t"), OWNER, REPO, WHEN - timedelta(days=2)
    )
    assert [a.id for a in arts] == [1, 3]


@responses.activate
def test_listing_follows_full_page_that_is_only_partly_older():
    page1 = [_raw(i, 0.5) for i in range(99)] + [_raw(999, 30)]
    arts = _list_two_pages(page1)
    assert len(arts) == 100
    assert [c.request.params["page"] for c in responses.calls] == ["1", "2"]


@responses.activate
def test_listing_stops_on_full_page_of_expired_but_recent_artifacts_only_when_older():
    page1 = [_raw(i, 0.5, expired=True) for i in range(100)]
    arts = _list_two_pages(page1)
    assert [a.id for a in arts] == [7]
    assert len(responses.calls) == 2


@responses.activate
def test_listing_custom_name_is_sent_and_empty_payload_is_empty():
    responses.add(responses.GET, LIST_URL, json={})
    assert (
        list_report_artifacts(new_session("t"), OWNER, REPO, WHEN, name="other") == []
    )
    params = responses.calls[0].request.params
    assert dict(params) == {"name": "other", "per_page": "100", "page": "1"}
