import contextlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from quality_report import cli, mutation, store
from quality_report.mutation import build_summary, load_part

FIX = Path(__file__).parent / "fixtures" / "mutation"
CARGO = FIX / "cargo-mutants"
_CI_VARS = ("CI", "GITHUB_ACTIONS", "CI_COMMIT_SOURCE_BRANCH")


def _clear_ci_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("QUALITY_", "GITHUB_", "CI_")) or name in _CI_VARS:
            monkeypatch.delenv(name)


@pytest.fixture
def woodpecker_env(monkeypatch):
    _clear_ci_env(monkeypatch)
    for name, value in {
        "CI": "woodpecker",
        "CI_REPO_NAME": "padel-score",
        "CI_COMMIT_SHA": "abc123",
        "CI_COMMIT_BRANCH": "main",
        "CI_PIPELINE_NUMBER": "7",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def cargo_dir(tmp_path):
    shutil.copytree(CARGO, tmp_path, dirs_exist_ok=True)
    return tmp_path


@pytest.mark.usefixtures("woodpecker_env")
def test_prints_summary_for_a_directory(cargo_dir, capsys):
    assert cli.main(["mutation", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    s = json.loads(out)
    assert (s["repo"], s["commit"], s["branch"], s["ci_system"], s["run_ref"]) == (
        "padel-score",
        "abc123",
        "main",
        "woodpecker",
        "7",
    )
    assert s["tool"] == "cargo-mutants" and s["score"] == 96.7 and len(s["parts"]) == 2
    assert s["ran_at"].endswith("+00:00")
    assert "stored" not in err


@pytest.mark.usefixtures("woodpecker_env")
def test_parts_paths_are_relative_to_the_working_directory(
    cargo_dir, monkeypatch, capsys
):
    monkeypatch.chdir(cargo_dir)
    assert cli.main(["mutation", str(cargo_dir)]) == 0
    paths = [p["path"] for p in json.loads(capsys.readouterr().out)["parts"]]
    assert paths == [
        str(Path("scoring/mutants.out/outcomes.json")),
        str(Path("server/mutants.out/outcomes.json")),
    ]


@pytest.mark.usefixtures("woodpecker_env")
def test_paths_outside_the_working_directory_stay_as_given(
    cargo_dir, monkeypatch, capsys
):
    elsewhere = cargo_dir / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert cli.main(["mutation", "../server"]) == 0
    paths = [p["path"] for p in json.loads(capsys.readouterr().out)["parts"]]
    assert paths == [str(Path("../server/mutants.out/outcomes.json"))]


@pytest.mark.usefixtures("woodpecker_env")
def test_explicit_files_with_other_names(tmp_path, capsys):
    stats = FIX / "mutmut" / "mutmut-cicd-stats.json"
    files = []
    for package in ("service", "worker"):
        target = tmp_path / package / "stats.json"
        target.parent.mkdir()
        shutil.copy(stats, target)
        files.append(str(target))
    assert cli.main(["mutation", *files]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["tool"] == "mutmut" and len(s["parts"]) == 2
    assert (s["caught"], s["timeout"], s["missed"]) == (6380, 24, 1168)
    assert s["score"] == 84.6


@pytest.mark.usefixtures("woodpecker_env")
def test_tool_option_is_passed_to_the_parser(tmp_path, capsys):
    shutil.copy(FIX / "mutmut" / "mutmut-cicd-stats.json", tmp_path / "a.json")
    assert cli.main(["mutation", "--tool", "mutmut", str(tmp_path / "a.json")]) == 0
    assert json.loads(capsys.readouterr().out)["tool"] == "mutmut"


@pytest.mark.usefixtures("woodpecker_env")
def test_no_result_file_exits_2(tmp_path, capsys):
    (tmp_path / "mutants.json").write_text("{}")  # cargo's other file: not a result
    assert cli.main(["mutation", str(tmp_path)]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "no mutation result file" in err


@pytest.mark.usefixtures("woodpecker_env")
def test_missing_path_exits_2(tmp_path, capsys):
    # An unmatched shell glob arrives as a literal path.
    assert cli.main(["mutation", str(tmp_path / "*" / "mutation.json")]) == 2
    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("woodpecker_env")
def test_missing_path_beside_a_found_one_warns(cargo_dir, capsys):
    missing = cargo_dir / "web" / "mutants.out" / "outcomes.json"
    assert cli.main(["mutation", str(cargo_dir), str(missing)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["score"] == 96.7
    assert err == f"quality-report: warning: {missing} not found\n"


@pytest.mark.usefixtures("woodpecker_env")
def test_tool_option_narrows_the_directory_search(tmp_path, capsys):
    shutil.copy(FIX / "stryker" / "mutation.json", tmp_path)
    shutil.copytree(CARGO / "server", tmp_path, dirs_exist_ok=True)
    assert (tmp_path / "mutants.out" / "outcomes.json").is_file()
    assert cli.main(["mutation", "--tool", "stryker", str(tmp_path)]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["tool"] == "stryker" and len(s["parts"]) == 1


@pytest.mark.usefixtures("woodpecker_env")
def test_unparseable_exits_1(tmp_path, capsys):
    (tmp_path / "mutation.json").write_text("{not json")
    assert cli.main(["mutation", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "not valid JSON" in err

    stryker = FIX / "stryker" / "mutation.json"
    assert cli.main(["mutation", "--tool", "mutmut", str(stryker)]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "mutmut" in err


@pytest.mark.usefixtures("woodpecker_env")
def test_unreadable_file_exits_1_naming_only_the_path(tmp_path, monkeypatch, capsys):
    (tmp_path / "gremlins.json").write_text('{"secret": "content"}')

    def refuse(path, tool="auto"):
        raise PermissionError(13, "Permission denied: secret content")

    monkeypatch.setattr(mutation, "load_part", refuse)
    assert cli.main(["mutation", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == "" and str(tmp_path / "gremlins.json") in err
    assert "secret" not in err


@pytest.mark.usefixtures("woodpecker_env")
def test_several_tools_exit_1(tmp_path, capsys):
    shutil.copy(FIX / "mutmut" / "mutmut-cicd-stats.json", tmp_path)
    shutil.copy(FIX / "gremlins" / "gremlins.json", tmp_path)
    assert cli.main(["mutation", str(tmp_path)]) == 1
    assert "several tools" in capsys.readouterr().err


@pytest.mark.usefixtures("woodpecker_env")
def test_no_scored_mutants_exits_1(tmp_path, capsys):
    (tmp_path / "gremlins.json").write_text('{"test_efficacy": 0, "files": null}')
    assert cli.main(["mutation", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "no mutant was scored" in err


@pytest.mark.usefixtures("woodpecker_env")
def test_store_without_db_url_warns_and_exits_0(cargo_dir, capsys):
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["score"] == 96.7
    assert "mutation score not stored: QUALITY_DB_URL is not set" in err


def test_store_without_run_ref_warns_and_exits_0(cargo_dir, monkeypatch, capsys):
    _clear_ci_env(monkeypatch)
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:dummy@127.0.0.1:1/x")
    monkeypatch.chdir(cargo_dir)

    def must_not_connect(url):
        raise AssertionError("connected without a run reference")

    monkeypatch.setattr(store, "connect", must_not_connect)
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    s = json.loads(out)
    assert s["run_ref"] is None and s["ci_system"] == "local"
    assert (
        "mutation score not stored: no run reference "
        "(CI_PIPELINE_NUMBER or QUALITY_RUN)"
    ) in err


@pytest.mark.usefixtures("woodpecker_env")
def test_quality_run_overrides_the_run_reference(cargo_dir, monkeypatch, capsys):
    monkeypatch.setenv("QUALITY_RUN", "manual-1")
    assert cli.main(["mutation", str(cargo_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["run_ref"] == "manual-1"


@pytest.mark.usefixtures("woodpecker_env")
def test_store_failure_is_a_warning_without_secrets(cargo_dir, monkeypatch, capsys):
    monkeypatch.setenv(
        "QUALITY_DB_URL", "postgresql://quality_writer:hunter2@127.0.0.1:1/quality"
    )
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["score"] == 96.7
    assert "mutation score not stored: OperationalError" in err
    assert "hunter2" not in out + err and "127.0.0.1" not in err


@pytest.mark.parametrize(
    "exc", [ValueError("bad dsn hunter2"), OSError("no route hunter2")]
)
@pytest.mark.usefixtures("woodpecker_env")
def test_store_value_and_os_errors_are_warnings_with_class_only(
    cargo_dir, monkeypatch, capsys, exc
):
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:hunter2@db/quality")

    def boom(url):
        raise exc

    monkeypatch.setattr(store, "connect", boom)
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["score"] == 96.7
    assert err.strip().endswith(f"mutation score not stored: {type(exc).__name__}")
    assert "hunter2" not in out + err


@pytest.mark.usefixtures("woodpecker_env")
def test_store_database_error_warning_names_class_and_sqlstate(
    cargo_dir, monkeypatch, capsys
):
    class Rejected(psycopg.DataError):
        sqlstate = "22003"

    calls = _fake_store(monkeypatch, inserted=True)

    def insert(conn, summary):
        raise Rejected("out of range postgresql://u:hunter2@db/q")

    monkeypatch.setattr(store, "insert_mutation_run", insert)
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    err = capsys.readouterr().err
    assert calls == []
    assert err.strip().endswith("mutation score not stored: Rejected (sqlstate 22003)")
    assert "hunter2" not in err


@pytest.mark.usefixtures("woodpecker_env")
def test_store_malformed_url_is_a_warning_without_secrets(
    cargo_dir, monkeypatch, capsys
):
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:pa%zzsecret@host/db")
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert "not stored" in err and "pa%zzsecret" not in out + err


def _fake_store(monkeypatch, inserted: bool) -> list:
    calls = []
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:dummy@db/quality")
    monkeypatch.setattr(store, "connect", lambda url: contextlib.nullcontext("conn"))

    def insert(conn, summary):
        calls.append((conn, summary))
        return inserted

    monkeypatch.setattr(store, "insert_mutation_run", insert)
    return calls


@pytest.mark.usefixtures("woodpecker_env")
def test_store_inserts_the_summary(cargo_dir, monkeypatch, capsys):
    calls = _fake_store(monkeypatch, inserted=True)
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert calls == [("conn", json.loads(out))]
    assert err.strip().endswith("stored") and "already" not in err

    calls = _fake_store(monkeypatch, inserted=False)
    assert cli.main(["mutation", "--store", str(cargo_dir)]) == 0
    out, err = capsys.readouterr()
    assert len(calls) == 1 and "already stored" in err and "stored" not in out


# --- store functions without a database ---------------------------------------------


class _FakeCursor:
    rowcount = 1

    def fetchall(self):
        return [("11",), ("12",)]


class _FakeConn:
    def __init__(self):
        self.executed = []
        self.commits = 0

    def execute(self, query, params):
        self.executed.append((query, params))
        return _FakeCursor()

    def commit(self):
        self.commits += 1


def _summary(repo: str, ci_system: str = "github", run_ref: str = "1") -> dict:
    parts = [
        load_part(CARGO / crate / "mutants.out" / "outcomes.json")
        for crate in ("server", "scoring")
    ]
    return build_summary(
        parts,
        repo=repo,
        commit="abc123",
        branch="main",
        ci_system=ci_system,
        run_ref=run_ref,
        ran_at=datetime(2026, 12, 8, 3, 0, tzinfo=UTC),
    )


def test_mutation_row_maps_the_summary():
    summary = _summary("padel-score")
    row = store.mutation_row(summary)
    assert row["repo"] == "padel-score" and row["run_ref"] == "1"
    assert (row["caught"], row["timeout"], row["missed"], row["excluded"]) == (
        231,
        2,
        8,
        30,
    )
    assert row["score"] == 96.7 and row["total"] == summary["total"]
    assert row["parts"] == summary["parts"] and row["raw"] is summary


def test_insert_mutation_run_commits_and_wraps_json():
    conn = _FakeConn()
    summary = _summary("padel-score")
    assert store.insert_mutation_run(conn, summary) is True
    ((query, params),) = conn.executed
    assert "ON CONFLICT (repo, ci_system, run_ref) DO NOTHING" in query
    assert params["raw"].obj is summary and params["parts"].obj == summary["parts"]
    assert conn.commits == 1


def test_stored_mutation_refs_queries_repo_and_ci_system():
    conn = _FakeConn()
    assert store.stored_mutation_refs(conn, "padel-score", "github") == {"11", "12"}
    ((_query, params),) = conn.executed
    assert params == ("padel-score", "github")


# --- database -----------------------------------------------------------------------


@pytest.mark.db
def test_writer_inserts_a_run_once(admin_url, writer_conn):
    summary = _summary("mutation-writer-once", ci_system="woodpecker", run_ref="7")
    assert store.insert_mutation_run(writer_conn, summary) is True
    assert store.insert_mutation_run(writer_conn, summary) is False
    with psycopg.connect(admin_url) as conn:
        row = conn.execute(
            "select tool, caught, total, score, parts, raw from mutation_runs "
            "where repo = 'mutation-writer-once'"
        ).fetchone()
    assert row[0] == "cargo-mutants" and row[1] == 231 and float(row[3]) == 96.7
    assert row[4] == summary["parts"] and row[5] == summary


@pytest.mark.db
def test_writer_cannot_read_mutation_runs(writer_conn):
    for column in ("raw", "score", "parts"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            writer_conn.execute(f"select {column} from mutation_runs")
        writer_conn.rollback()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        writer_conn.execute("delete from mutation_runs")
    writer_conn.rollback()


@pytest.mark.db
def test_grafana_reads_mutation_runs(writer_conn, grafana_conn):
    assert store.insert_mutation_run(writer_conn, _summary("mutation-grafana")) is True
    row = grafana_conn.execute(
        "select score, raw->>'tool' from mutation_runs where repo = 'mutation-grafana'"
    ).fetchone()
    grafana_conn.rollback()
    assert float(row[0]) == 96.7 and row[1] == "cargo-mutants"
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        grafana_conn.execute("delete from mutation_runs")
    grafana_conn.rollback()


@pytest.mark.db
def test_stored_mutation_refs(collector_conn):
    repo = "mutation-refs"
    for summary in (
        _summary(repo, "github", "101"),
        _summary(repo, "github", "102"),
        _summary(repo, "woodpecker", "103"),
        _summary("mutation-refs-other", "github", "104"),
    ):
        assert store.insert_mutation_run(collector_conn, summary) is True
    assert store.stored_mutation_refs(collector_conn, repo, "github") == {"101", "102"}
    assert (
        store.stored_mutation_refs(collector_conn, "mutation-none", "github") == set()
    )
    collector_conn.rollback()
