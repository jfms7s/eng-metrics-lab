"""The collector's mutation-report path: default branch only, forks rejected, capped reads."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import requests
import responses

import collector.main as cmain
from collector.github import BadReportError, download_report, new_session
from collector.main import collect_mutations, main

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
NOW = datetime.now(UTC)
OWNER, REPO, OTHER = "jfms7s", "padel-score", "kafka-web"
TOKEN = "ghp_supersecret_token_value"
API = f"https://api.github.com/repos/{OWNER}"

CARGO = {
    "server/mutants.out/outcomes.json": "cargo-mutants/server/mutants.out/outcomes.json",
    "scoring/mutants.out/outcomes.json": "cargo-mutants/scoring/mutants.out/outcomes.json",
}


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def zip_of(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def cargo_zip() -> bytes:
    return zip_of({member: fixture(src) for member, src in CARGO.items()})


def mutmut_zip() -> bytes:
    return zip_of({"mutmut-cicd-stats.json": fixture("mutmut/mutmut-cicd-stats.json")})


def artifact(
    id_, age_days=0.5, branch="main", sha=None, repo_id=None, head_repo_id=None
):
    run = {"head_branch": branch, "head_sha": sha or f"c{id_}"}
    if repo_id is not None:
        run["repository_id"] = repo_id
    if head_repo_id is not None:
        run["head_repository_id"] = head_repo_id
    return {
        "id": id_,
        "created_at": (NOW - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expired": False,
        "workflow_run": run,
    }


def add_repo(repo, artifacts, zips=None, branch="main"):
    """GitHub for `repo`: its default branch, its mutation-report listing and zips by id."""
    responses.add(responses.GET, f"{API}/{repo}", json={"default_branch": branch})
    responses.add(
        responses.GET, f"{API}/{repo}/actions/artifacts", json={"artifacts": artifacts}
    )
    for id_, body in (zips or {}).items():
        responses.add(
            responses.GET, f"{API}/{repo}/actions/artifacts/{id_}/zip", body=body
        )


def zip_calls() -> list[str]:
    return [c.request.url for c in responses.calls if c.request.url.endswith("/zip")]


def session():
    return new_session(TOKEN)


def since(days=14):
    return NOW - timedelta(days=days)


class Recorded(list):
    """Summaries passed to the fake insert_mutation_run; `known` feeds stored_mutation_refs."""

    def __init__(self):
        super().__init__()
        self.known: dict[str, set[str]] = {}


@pytest.fixture
def summaries(monkeypatch):
    recorded = Recorded()

    def fake_insert(conn, summary):
        recorded.append(summary)
        return True

    def fake_refs(conn, repo, ci_system):
        assert ci_system == "github"
        return recorded.known.get(repo, set())

    monkeypatch.setattr(cmain, "insert_mutation_run", fake_insert)
    monkeypatch.setattr(cmain, "stored_mutation_refs", fake_refs)
    return recorded


def counts(s):
    return (s.inserted, s.skipped, s.ignored, s.rejected, s.failed)


@responses.activate
def test_stores_a_default_branch_artifact(summaries, capsys):
    add_repo(REPO, [artifact(11, sha="abc123")], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 0)
    (summary,) = summaries
    assert summary["repo"] == REPO
    assert summary["commit"] == "abc123"
    assert summary["branch"] == "main"
    assert summary["ci_system"] == "github"
    assert summary["run_ref"] == "11"
    assert summary["tool"] == "cargo-mutants"
    assert summary["score"] == 96.7
    assert sorted(p["path"] for p in summary["parts"]) == sorted(CARGO)
    assert summary["ran_at"].startswith(
        (NOW - timedelta(days=0.5)).strftime("%Y-%m-%dT%H:%M")
    )
    listing = next(c for c in responses.calls if "actions/artifacts?" in c.request.url)
    assert listing.request.params["name"] == "mutation-report"
    out = capsys.readouterr().out
    assert (
        out == f"{REPO} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0\n"
    )


@responses.activate
def test_other_branch_artifacts_are_ignored_without_download(summaries, capsys):
    add_repo(REPO, [artifact(11, branch="feat/x")], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 1, 0, 0)
    assert zip_calls() == []
    assert len(responses.calls) == 2  # default branch and listing only
    assert capsys.readouterr().err == ""  # PR uploads recur every night: silent


@responses.activate
def test_default_branch_is_read_from_the_repository(summaries):
    add_repo(
        REPO,
        [artifact(11, branch="main"), artifact(12, branch="trunk")],
        {12: cargo_zip()},
        branch="trunk",
    )
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 1, 0, 0)
    assert [x["run_ref"] for x in summaries] == ["12"]


@responses.activate
def test_fork_artifact_on_a_branch_named_main_is_rejected(summaries, capsys):
    add_repo(REPO, [artifact(11, repo_id=10, head_repo_id=99)], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 1, 0)
    assert zip_calls() == []
    assert summaries == []
    assert "artifact 11 rejected (produced by a fork)" in capsys.readouterr().err


@responses.activate
def test_known_artifact_ids_are_skipped_without_download(summaries):
    summaries.known[REPO] = {"11"}
    add_repo(REPO, [artifact(11), artifact(12)], {11: cargo_zip(), 12: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 1, 0, 0, 0)
    assert zip_calls() == [f"{API}/{REPO}/actions/artifacts/12/zip"]


@responses.activate
def test_insert_conflict_counts_as_skipped(monkeypatch, summaries):
    monkeypatch.setattr(cmain, "insert_mutation_run", lambda conn, summary: False)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 1, 0, 0, 0)


@responses.activate
def test_only_result_files_are_read(monkeypatch, summaries):
    monkeypatch.setattr("collector.github.MAX_RESULT_BYTES", 10_000)
    server = fixture(CARGO["server/mutants.out/outcomes.json"])
    assert len(server) < 10_000
    body = zip_of(
        {
            "server/mutants.out/outcomes.json": server,
            "server/mutants.out/log/big.log": b"x" * 20_000,
            "server/mutants.out.old/outcomes.json": b"not json",
            "server/mutants.out/mutants.json": b"not json",
            "web/reports/mutation/stryker-incremental.json": b"not json",
            "node_modules/pkg/mutation.json": b"not json",
        }
    )
    add_repo(REPO, [artifact(11)], {11: body})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 0)
    (summary,) = summaries
    assert [p["path"] for p in summary["parts"]] == ["server/mutants.out/outcomes.json"]
    assert summary["caught"] == 41


@responses.activate
def test_directory_entries_are_skipped(summaries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.mkdir("outcomes.json")  # a directory whose name looks like a result file
        z.writestr("mutmut-cicd-stats.json", fixture("mutmut/mutmut-cicd-stats.json"))
    add_repo(REPO, [artifact(11)], {11: buf.getvalue()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 0)
    assert summaries[0]["score"] == 84.6


@responses.activate
def test_download_over_the_cap_fails_that_artifact(monkeypatch, summaries, capsys):
    monkeypatch.setattr("collector.github.MAX_MUTATION_DOWNLOAD_BYTES", 1_000)
    small = mutmut_zip()
    assert len(small) < 1_000
    add_repo(
        REPO, [artifact(11), artifact(12)], {11: b"x" * 1_001 + cargo_zip(), 12: small}
    )
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 1)
    assert [x["run_ref"] for x in summaries] == ["12"]
    assert "artifact 11 failed (BadReportError: artifact download exceeds" in (
        capsys.readouterr().err
    )


def test_streamed_mutation_download_over_the_cap_is_refused(monkeypatch):
    from collector.github import _stream_capped

    class Stub:
        headers: dict = {}  # noqa: RUF012

        @staticmethod
        def iter_content(_size):
            yield b"x" * 60
            yield b"x" * 60

    out = io.BytesIO()
    with pytest.raises(BadReportError, match="size limit"):
        _stream_capped(Stub, out, 100)
    assert len(out.getvalue()) <= 100
    out = io.BytesIO()
    _stream_capped(Stub, out, 120)
    assert out.getvalue() == b"x" * 120


def test_declared_length_over_the_cap_is_refused_before_reading():
    from collector.github import _stream_capped

    class Stub:
        headers = {"Content-Length": "101"}  # noqa: RUF012

        @staticmethod
        def iter_content(_size):
            raise AssertionError("the body must not be read")

    with pytest.raises(BadReportError, match="size limit"):
        _stream_capped(Stub, io.BytesIO(), 100)


@responses.activate
def test_result_file_over_the_cap_fails(monkeypatch, summaries, capsys):
    monkeypatch.setattr("collector.github.MAX_RESULT_BYTES", 100)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert summaries == []
    assert "exceeds the size limit" in capsys.readouterr().err


@responses.activate
def test_too_many_result_files_fails(monkeypatch, summaries, capsys):
    monkeypatch.setattr("collector.github.MAX_RESULT_FILES", 1)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert "more than 1 result files" in capsys.readouterr().err


@responses.activate
def test_artifact_without_result_files_fails(summaries, capsys):
    add_repo(REPO, [artifact(11)], {11: zip_of({"mutmut-results.txt": b"x"})})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert "artifact 11 has no mutation result file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body,message",
    [
        (b"not a zip", "artifact 11 is not a readable zip (BadZipFile)"),
        (
            zip_of({"mutmut-cicd-stats.json": b"{broken"}),
            "'mutmut-cicd-stats.json' is not valid JSON",
        ),
        (
            zip_of({"mutmut-cicd-stats.json": b"[" * 200_000}),
            "'mutmut-cicd-stats.json' is not valid JSON",
        ),
    ],
)
@responses.activate
def test_unreadable_archives_and_json_fail_with_our_message(
    summaries, capsys, body, message
):
    add_repo(REPO, [artifact(11)], {11: body})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert f"(BadReportError: {message}" in capsys.readouterr().err


@responses.activate
def test_unsupported_compression_fails(summaries, capsys):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_BZIP2) as z:
        z.writestr("mutmut-cicd-stats.json", fixture("mutmut/mutmut-cicd-stats.json"))
    add_repo(REPO, [artifact(11)], {11: buf.getvalue()})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert "unsupported compression method" in capsys.readouterr().err


@responses.activate
def test_nothing_scored_fails_and_stores_no_row(summaries, capsys):
    zeros = ("killed", "survived", "no_tests", "suspicious", "timeout", "segfault")
    stats = dict.fromkeys(zeros, 0) | {"skipped": 5}  # every mutant excluded
    body = zip_of({"mutmut-cicd-stats.json": json.dumps(stats).encode()})
    add_repo(REPO, [artifact(11)], {11: body})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    assert summaries == []
    assert "(MutationParseError: no mutant was scored" in capsys.readouterr().err


@responses.activate
def test_wrong_shape_names_the_member_but_not_its_content(summaries, capsys):
    body = zip_of({"a/mutation.json": b'{"secret_source": "password123"}'})
    add_repo(REPO, [artifact(11)], {11: body})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    err = capsys.readouterr().err
    assert "(MutationParseError: 'a/mutation.json':" in err
    assert "password123" not in err and "secret_source" not in err


@pytest.mark.parametrize(
    "make_zip",
    [
        lambda name: zip_of({name: b"{broken"}),
        lambda name: zip_of({name: b"{}"}),
    ],
)
@responses.activate
def test_member_names_in_warnings_cannot_forge_log_lines(summaries, capsys, make_zip):
    name = "x\nquality-report: warning: forged" + "y" * 200 + "/outcomes.json"
    add_repo(REPO, [artifact(11)], {11: make_zip(name)})
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (0, 0, 0, 0, 1)
    (warning,) = capsys.readouterr().err.splitlines()
    assert "x\\nquality-report: warning: forged" in warning
    assert repr(name)[:80] in warning and repr(name)[:81] not in warning


@responses.activate
def test_raw_member_name_is_kept_as_the_part_path(summaries):
    name = "odd\tdir/mutmut-cicd-stats.json"
    body = zip_of({name: fixture("mutmut/mutmut-cicd-stats.json")})
    add_repo(REPO, [artifact(11)], {11: body})
    collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert [p["path"] for p in summaries[0]["parts"]] == [name]


@responses.activate
def test_default_branch_and_stored_refs_are_read_once_per_repo(monkeypatch, summaries):
    refs_calls = []

    def fake_refs(conn, repo, ci_system):
        refs_calls.append(repo)
        return {"13"}

    monkeypatch.setattr(cmain, "stored_mutation_refs", fake_refs)
    add_repo(
        REPO,
        [artifact(11), artifact(12), artifact(13), artifact(14, branch="pr")],
        {11: cargo_zip(), 12: cargo_zip()},
    )
    s = collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert counts(s) == (2, 1, 1, 0, 0)
    assert refs_calls == [REPO]
    lookups = [c for c in responses.calls if c.request.url == f"{API}/{REPO}"]
    assert len(lookups) == 1


@responses.activate
def test_insert_database_error_rolls_back_and_the_next_artifact_is_stored(
    monkeypatch, capsys
):
    class Rejected(psycopg.DataError):
        sqlstate = "22003"

    seen = []

    def insert(conn, summary):
        seen.append(summary["run_ref"])
        if summary["run_ref"] == "11":
            raise Rejected("value out of range postgresql://u:dbpass@h/q")
        return True

    monkeypatch.setattr(cmain, "insert_mutation_run", insert)
    monkeypatch.setattr(cmain, "stored_mutation_refs", lambda *a: set())
    conn = FakeConn()
    add_repo(REPO, [artifact(11), artifact(12)], {11: cargo_zip(), 12: mutmut_zip()})
    s = collect_mutations(conn, session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 1)
    assert seen == ["11", "12"] and conn.rollbacks == 1
    err = capsys.readouterr().err
    assert "artifact 11 failed (Rejected (sqlstate 22003))" in err
    assert "dbpass" not in err


# --- main ---

ENV = {
    "QUALITY_COLLECTOR_URL": "postgresql://u:dbpass@h/quality",
    "GITHUB_TOKEN": TOKEN,
    "QUALITY_GITHUB_OWNER": OWNER,
    "QUALITY_GITHUB_REPOS": "quality-only",
    "QUALITY_MUTATION_REPOS": f" {REPO} , ,{OTHER} ",
}


class FakeConn:
    """Records the transaction calls the collector makes."""

    def __init__(self):
        self.calls: list[str] = []

    @property
    def rollbacks(self):
        return self.calls.count("rollback")

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def main_env(monkeypatch, summaries):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cmain, "connect", lambda url: FakeConn())
    responses.add(
        responses.GET, f"{API}/quality-only/actions/artifacts", json={"artifacts": []}
    )
    return summaries


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_runs_mutation_repos_after_the_quality_repos(capsys):
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "quality-only inserted=0 skipped=0 rejected=0 failed=0",
        f"{REPO} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0",
        f"{OTHER} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0",
    ]


@responses.activate
def test_lookback_is_14_days(main_env):
    add_repo(REPO, [artifact(11, age_days=13), artifact(12, age_days=15)])
    responses.add(
        responses.GET, f"{API}/{REPO}/actions/artifacts/11/zip", body=cargo_zip()
    )
    add_repo(OTHER, [])
    assert main(["collect"]) == 0
    assert [x["run_ref"] for x in main_env] == ["11"]
    assert zip_calls() == [f"{API}/{REPO}/actions/artifacts/11/zip"]


def _baseline_only_cargo() -> bytes:
    outcomes = {
        "total_mutants": 0,
        "outcomes": [{"scenario": "Baseline", "summary": "Success"}],
    }
    return zip_of({"mutants.out/outcomes.json": json.dumps(outcomes).encode()})


# Content failures recur every night for the artifact's 14 days, so they count as failed and
# warn, but never make the run exit 1 (that would keep CronJobNoRecentSuccess firing).
@pytest.mark.parametrize(
    "body",
    [
        zip_of({"outcomes.json": b"{}"}),  # wrong shape
        _baseline_only_cargo(),  # nothing scored
        zip_of({"gremlins.json": b'{"test_efficacy": 0, "files": null}'}),
        zip_of({"mutmut-results.txt": b"x"}),  # no result file
        b"x" * 1_001,  # over the download cap
    ],
)
@pytest.mark.usefixtures("main_env")
@responses.activate
def test_content_failure_counts_and_warns_but_exits_0(monkeypatch, capsys, body):
    monkeypatch.setattr("collector.github.MAX_MUTATION_DOWNLOAD_BYTES", 1_000)
    add_repo(REPO, [artifact(11)], {11: body})
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 0
    captured = capsys.readouterr()
    out = captured.out
    assert f"{REPO} mutation inserted=0 skipped=0 ignored=0 rejected=0 failed=1" in out
    assert f"{OTHER} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0" in out
    assert f"{REPO}: artifact 11 failed (" in captured.err


@pytest.mark.parametrize(
    "zip_response",
    [
        {"status": 500},
        {"status": 410},
        {"body": requests.ConnectionError("reset postgresql://u:dbpass@h/q")},
    ],
)
@pytest.mark.usefixtures("main_env")
@responses.activate
def test_download_transport_failure_exits_1(capsys, zip_response):
    responses.add(
        responses.GET, f"{API}/{REPO}/actions/artifacts/11/zip", **zip_response
    )
    add_repo(REPO, [artifact(11)])
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    out = captured.out
    assert f"{REPO} mutation inserted=0 skipped=0 ignored=0 rejected=0 failed=1" in out
    assert f"{OTHER} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0" in out
    assert f"{REPO}: artifact 11 failed (" in captured.err
    assert "dbpass" not in captured.out + captured.err


@responses.activate
def test_insert_database_error_exits_1(monkeypatch, main_env, capsys):
    class Rejected(psycopg.DataError):
        sqlstate = "22003"

    def insert(conn, summary):
        raise Rejected("value out of range")

    monkeypatch.setattr(cmain, "insert_mutation_run", insert)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    add_repo(OTHER, [])
    assert main(["collect"]) == 1
    assert (
        f"{REPO} mutation inserted=0 skipped=0 ignored=0 rejected=0 failed=1"
        in capsys.readouterr().out
    )


# An unforeseen exception is a bug, not a recurring content failure: it fails the run, but
# the remaining artifacts and repos are still collected.
@pytest.mark.parametrize(
    "exc", [RuntimeError("boom"), KeyError("k"), TypeError("t"), ValueError("v")]
)
@responses.activate
def test_unexpected_exception_exits_1_and_the_run_continues(
    monkeypatch, main_env, capsys, exc
):
    def insert(conn, summary):
        if summary["run_ref"] == "11":
            raise exc
        main_env.append(summary)
        return True

    monkeypatch.setattr(cmain, "insert_mutation_run", insert)
    add_repo(REPO, [artifact(11), artifact(12)], {11: cargo_zip(), 12: cargo_zip()})
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    out = captured.out
    assert f"{REPO} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=1" in out
    assert f"{OTHER} mutation inserted=1 skipped=0 ignored=0 rejected=0 failed=0" in out
    assert [s["run_ref"] for s in main_env] == ["12", "21"]
    assert f"{REPO}: artifact 11 failed ({type(exc).__name__})" in captured.err


@responses.activate
def test_quality_report_content_failure_still_exits_1(main_env, capsys):
    responses.replace(
        responses.GET,
        f"{API}/quality-only/actions/artifacts",
        json={"artifacts": [artifact(31)]},
    )
    responses.add(
        responses.GET,
        f"{API}/quality-only/actions/artifacts/31/zip",
        body=zip_of({"other.txt": b"x"}),
    )
    add_repo(REPO, [])
    add_repo(OTHER, [])
    assert main(["collect"]) == 1
    assert "quality-only inserted=0 skipped=0 rejected=0 failed=1" in (
        capsys.readouterr().out
    )


@responses.activate
def test_stored_refs_transaction_ends_before_any_download(monkeypatch, summaries):
    conn = FakeConn()

    def refs(c, repo, ci_system):
        c.calls.append("select")
        return set()

    download = cmain.download_mutation_parts

    def recorded_download(*args):
        conn.calls.append("download")
        return download(*args)

    monkeypatch.setattr(cmain, "stored_mutation_refs", refs)
    monkeypatch.setattr(cmain, "download_mutation_parts", recorded_download)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    s = collect_mutations(conn, session(), OWNER, REPO, since())
    assert counts(s) == (1, 0, 0, 0, 0)
    assert conn.calls == ["select", "commit", "download"]


@pytest.mark.db
def test_known_refs_leaves_no_transaction_open(collector_conn):
    assert cmain._known_refs(collector_conn, "mutation-no-open-transaction") == set()
    status = collector_conn.info.transaction_status
    assert status == psycopg.pq.TransactionStatus.IDLE


@pytest.mark.parametrize("value", [None, "", " , "])
@pytest.mark.usefixtures("main_env")
@responses.activate
def test_mutation_repos_unset_runs_quality_only(monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv("QUALITY_MUTATION_REPOS")
    else:
        monkeypatch.setenv("QUALITY_MUTATION_REPOS", value)
    assert main(["collect"]) == 0
    out = capsys.readouterr().out
    assert "mutation" not in out
    assert out == "quality-only inserted=0 skipped=0 rejected=0 failed=0\n"


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_default_branch_lookup_401_is_reported_and_never_leaks_the_token(capsys):
    responses.add(
        responses.GET, f"{API}/{REPO}", status=401, json={"message": "Bad credentials"}
    )
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert f"error: {OWNER}/{REPO}: GitHub returned HTTP 401" in captured.err
    assert f"{OTHER} mutation inserted=1" in captured.out
    assert TOKEN not in captured.out + captured.err
    assert "dbpass" not in captured.out + captured.err


@responses.activate
def test_stored_refs_database_error_fails_that_repo_and_the_run_continues(
    monkeypatch, main_env, capsys
):
    class UndefinedTable(psycopg.errors.UndefinedTable):
        sqlstate = "42P01"

    conn = FakeConn()
    monkeypatch.setattr(cmain, "connect", lambda url: conn)

    def refs(c, repo, ci_system):
        if repo == REPO:
            raise UndefinedTable("relation mutation_runs postgresql://u:dbpass@h/q")
        return set()

    monkeypatch.setattr(cmain, "stored_mutation_refs", refs)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    add_repo(OTHER, [artifact(21)], {21: mutmut_zip()})
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert (
        f"{REPO} mutation inserted=0 skipped=0 ignored=0 rejected=0 failed=1"
        in captured.out
    )
    assert f"{OTHER} mutation inserted=1" in captured.out
    assert conn.rollbacks == 1
    assert zip_calls() == [f"{API}/{OTHER}/actions/artifacts/21/zip"]
    assert (
        f"{REPO}: stored mutation runs not readable (UndefinedTable (sqlstate 42P01))"
        in captured.err
    )
    assert "dbpass" not in captured.out + captured.err


@responses.activate
def test_stored_refs_connection_loss_still_ends_the_run(monkeypatch, main_env, capsys):
    def refs(c, repo, ci_system):
        raise psycopg.OperationalError("server closed postgresql://u:dbpass@h/q")

    monkeypatch.setattr(cmain, "stored_mutation_refs", refs)
    add_repo(REPO, [artifact(11)], {11: cargo_zip()})
    assert main(["collect"]) == 1
    err = capsys.readouterr().err
    assert "error: database error: OperationalError" in err and "dbpass" not in err


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"status": 500}, "repository lookup failed with HTTP 500"),
        ({"body": "not json"}, "has no default branch"),
        ({"json": {"default_branch": ""}}, "has no default branch"),
        ({"json": ["main"]}, "has no default branch"),
    ],
)
@pytest.mark.usefixtures("summaries")
@responses.activate
def test_unusable_default_branch_lookup_raises_collector_error(kwargs, message):
    from collector.github import CollectorError

    responses.add(responses.GET, f"{API}/{REPO}", **kwargs)
    with pytest.raises(CollectorError, match=message):
        collect_mutations(FakeConn(), session(), OWNER, REPO, since())


@pytest.mark.usefixtures("summaries")
@responses.activate
def test_default_branch_network_error_never_leaks_the_token():
    import requests

    from collector.github import CollectorError

    responses.add(
        responses.GET, f"{API}/{REPO}", body=requests.ConnectionError(f"x {TOKEN}")
    )
    with pytest.raises(CollectorError, match="repository lookup failed") as info:
        collect_mutations(FakeConn(), session(), OWNER, REPO, since())
    assert TOKEN not in str(info.value)


@responses.activate
def test_quality_download_cap_unchanged():
    url = f"{API}/{REPO}/actions/artifacts/9/zip"
    responses.add(responses.GET, url, body=b"x" * (11 * 1024 * 1024))
    with pytest.raises(BadReportError, match="size limit"):
        download_report(session(), OWNER, REPO, 9)
