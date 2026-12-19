import json
import secrets
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from collector.migrate import migrate
from quality_report import cli
from quality_report.deadcode import KINDS
from quality_report.store import connect, has_measurement, insert_report, report_row

SAMPLE = Path(__file__).parent / "fixtures" / "sample-report.json"


def test_sample_fixture_matches_real_report_shape():
    from quality_report.ci import RunContext
    from quality_report.complexity import (
        FunctionStat,
        summarize_cognitive,
        summarize_complexity,
        summarize_size,
    )
    from quality_report.coverage import CoverageData, FileCoverage, summarize_coverage
    from quality_report.report import build_report
    from quality_report.testgap import score_functions, summarize_test_gap

    sample = json.loads(SAMPLE.read_text())
    fns = [
        FunctionStat(name="f", file="a.py", ccn=11, nloc=3, start=1, end=2, cognitive=4)
    ]
    ctx = RunContext(repo="r", commit="c", branch="b", ci_system="github", run="1")
    cov = CoverageData(
        files={"a.py": FileCoverage(lines={1: 1}, branches={"1,0,0": 1})},
        languages=["python"],
        untested_languages=[],
        branch_languages=["python"],
        unmatched_files=0,
    )
    real = build_report(
        ctx,
        ["python"],
        {"lizard": "1"},
        summarize_size(fns),
        {"percent": 1.0, "duplicated_lines": 1, "clones": 1, "min_tokens": 50},
        {"total": 0, "by_kind": dict.fromkeys(KINDS, 0)},
        summarize_complexity(fns, 10),
        {"result": "pass", "baseline_commit": None, "violations": []},
        cognitive=summarize_cognitive(fns, 15),
        coverage=summarize_coverage(cov),
        test_gap=summarize_test_gap(*score_functions(fns, cov)),
    )
    assert set(sample) == set(real)
    for section in (
        "ci",
        "size",
        "duplication",
        "dead_code",
        "complexity",
        "cognitive",
        "coverage",
        "test_gap",
        "ratchet",
    ):
        assert set(sample[section]) == set(real[section]), section
    assert set(sample["dead_code"]["by_kind"]) == set(KINDS)
    assert sample["dead_code"]["total"] == sum(sample["dead_code"]["by_kind"].values())
    assert set(real["ci"]) == {"system", "run"}
    assert isinstance(sample["tools"], dict)


def test_report_row_maps_columns():
    row = report_row(json.loads(SAMPLE.read_text()))
    assert row["dup_percent"] == 3.4 and row["cc_over"] == 57
    assert row["cc_over_by"] == {"7": 112, "10": 57, "15": 19}
    assert row["ratchet_result"] == "pass" and row["raw"]["schema"] == 1
    assert (
        row["ci_system"] == "github"
        and row["nloc"] == 18400
        and row["functions"] == 950
    )
    assert row["dead_total"] == 23 and row["cc_max"] == 48


NEW_COLUMNS = (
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
)


def test_report_row_new_columns():
    row = report_row(json.loads(SAMPLE.read_text()))
    assert row["cog_threshold"] == 15 and row["cog_over"] == 21
    assert row["cog_over_by"] == {"10": 48, "15": 21, "25": 6}
    assert row["cog_max"] == 61 and row["cog_p95"] == 14 and row["cog_avg"] == 3.9
    assert row["cov_lines"] == 71.3 and row["cov_branches"] == 55.0
    assert row["crap_over"] == 12 and row["crap_max"] == 210.5


def test_report_row_new_columns_null_for_old_report():
    old = json.loads(SAMPLE.read_text())
    for key in ("cognitive", "coverage", "test_gap"):
        del old[key]
    row = report_row(old)
    assert [row[c] for c in NEW_COLUMNS] == [None] * 10


def test_report_row_null_metrics():
    r = json.loads(SAMPLE.read_text()) | {"dead_code": None}
    assert report_row(r)["dead_total"] is None
    assert report_row(r)["dead_by_kind"] is None


def test_report_row_all_sections_null():
    r = json.loads(SAMPLE.read_text()) | {
        "duplication": None,
        "complexity": None,
        "size": None,
        "ratchet": None,
    }
    row = report_row(r)
    assert row["dup_percent"] is None and row["cc_over_by"] is None
    assert row["nloc"] is None and row["ratchet_result"] is None


# What an empty checkout (a failed clone) produces: every metric section null.
UNMEASURED = {
    "size": None,
    "duplication": None,
    "dead_code": None,
    "complexity": None,
    "cognitive": None,
    "coverage": None,
    "test_gap": None,
}


def test_has_measurement_false_when_every_metric_is_null():
    assert not has_measurement(json.loads(SAMPLE.read_text()) | UNMEASURED)


def test_has_measurement_true_for_a_real_report():
    assert has_measurement(json.loads(SAMPLE.read_text()))


@pytest.mark.parametrize("section", sorted(UNMEASURED))
def test_has_measurement_true_with_one_section(section):
    sample = json.loads(SAMPLE.read_text())
    r = sample | UNMEASURED | {section: sample[section]}
    assert has_measurement(r)


def test_has_measurement_ignores_thresholds_and_ratchet():
    r = json.loads(SAMPLE.read_text()) | UNMEASURED
    assert report_row(r)["ratchet_result"] is not None
    assert not has_measurement(r)


def test_store_refuses_unmeasured_report(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:secret@localhost:1/x")

    def no_connect(url):
        raise AssertionError("an unmeasured report must not reach the database")

    monkeypatch.setattr(cli.store, "connect", no_connect)
    path = tmp_path / "report.json"
    path.write_text(json.dumps(json.loads(SAMPLE.read_text()) | UNMEASURED))
    assert cli.main(["store", str(path)]) == 2
    out = capsys.readouterr()
    assert "no measured metric" in out.err and out.out == ""


def test_store_requires_db_url(monkeypatch, capsys):
    monkeypatch.delenv("QUALITY_DB_URL", raising=False)
    assert cli.main(["store", str(SAMPLE)]) == 2
    assert "QUALITY_DB_URL" in capsys.readouterr().err


def test_store_unreadable_report(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("QUALITY_DB_URL", "postgresql://u:secret@localhost:1/x")
    assert cli.main(["store", str(tmp_path / "missing.json")]) == 2


def test_store_db_error_hides_url(monkeypatch, capsys):
    monkeypatch.setenv(
        "QUALITY_DB_URL", "postgresql://u:secret@127.0.0.1:1/x?connect_timeout=2"
    )
    assert cli.main(["store", str(SAMPLE)]) == 1
    assert "secret" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "url, secret",
    [
        ("u:secret@host/db", "secret"),
        ("postgresql://u:pa%zzsecret@host/db", "pa%zzsecret"),
    ],
)
def test_store_malformed_url_hides_secret(monkeypatch, capsys, url, secret):
    monkeypatch.setenv("QUALITY_DB_URL", url)
    assert cli.main(["store", str(SAMPLE)]) == 1
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err


@pytest.mark.db
def test_migrate_is_idempotent(admin_url, passwords):
    migrate(admin_url, passwords)
    migrate(admin_url, passwords)


# Frozen snapshot of the 0.2.0 schema; do not update it with schema.sql.
_V020_SCHEMA = """
create table quality_reports (
  repo text not null, commit text not null, branch text not null,
  generated_at timestamptz not null, ci_system text not null,
  dup_percent numeric, dup_lines int, dup_clones int,
  dead_total int, dead_by_kind jsonb,
  cc_threshold int, cc_over int, cc_over_by jsonb, cc_max int, cc_p95 numeric, cc_avg numeric,
  nloc int, functions int,
  ratchet_result text, ratchet_violations jsonb,
  raw jsonb not null,
  primary key (repo, commit, branch)
);
"""


@pytest.mark.db
def test_migrate_adds_new_columns_to_existing_table(_server_url, passwords):
    name = f"quality_test_{secrets.token_hex(4)}"
    with psycopg.connect(_server_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_conninfo(_server_url, dbname=name)
    try:
        with psycopg.connect(url) as conn:
            conn.execute(_V020_SCHEMA)
        migrate(url, passwords)
        migrate(url, passwords)
        with psycopg.connect(url) as conn:
            found = {
                r[0]
                for r in conn.execute(
                    "select column_name from information_schema.columns "
                    "where table_name = 'quality_reports'"
                )
            }
        assert set(NEW_COLUMNS) <= found
    finally:
        with psycopg.connect(_server_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.mark.db
def test_writer_inserts_new_columns(admin_url, writer_conn, sample):
    other = sample | {"branch": "feature/new-columns"}
    assert insert_report(writer_conn, other) is True
    with psycopg.connect(admin_url) as conn:
        row = conn.execute(
            "select cog_over_by, cog_max, cov_lines, crap_over from quality_reports "
            "where branch = 'feature/new-columns'"
        ).fetchone()
    assert row[0] == {"10": 48, "15": 21, "25": 6}
    assert row[1] == 61 and float(row[2]) == 71.3 and row[3] == 12


@pytest.mark.db
def test_insert_duplicate_is_noop(writer_conn, sample):
    assert insert_report(writer_conn, sample) is True
    assert insert_report(writer_conn, sample) is False


@pytest.mark.db
def test_writer_cannot_read_or_delete(writer_conn):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        writer_conn.execute("select raw from quality_reports")
    writer_conn.rollback()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        writer_conn.execute("delete from quality_reports")
    writer_conn.rollback()


@pytest.mark.db
def test_grafana_can_only_select(grafana_conn):
    grafana_conn.execute("select count(*) from quality_reports")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        grafana_conn.execute(
            "insert into hotspots values ('r', current_date, 'f', 1, null, 1, 1, 1, 1)"
        )
    grafana_conn.rollback()


@pytest.mark.db
def test_stored_row_round_trips(admin_url, passwords, writer_conn, sample):
    other = sample | {"branch": "feature/x"}
    assert insert_report(writer_conn, other) is True
    with psycopg.connect(admin_url) as conn:
        row = conn.execute(
            "select cc_over_by, dup_percent, raw->>'schema' from quality_reports "
            "where branch = 'feature/x'"
        ).fetchone()
    assert (
        row[0] == {"7": 112, "10": 57, "15": 19}
        and float(row[1]) == 3.4
        and row[2] == "1"
    )


def test_connect_sets_a_connect_timeout(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        psycopg, "connect", lambda url, **kw: seen.update(url=url, **kw)
    )
    connect("postgresql://u@h/db")
    assert seen == {"url": "postgresql://u@h/db", "connect_timeout": 10}
