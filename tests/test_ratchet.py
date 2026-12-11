import json
from datetime import UTC, datetime

import pytest

from quality_report.cli import main
from quality_report.ratchet import can_tighten, check, make_baseline, tighten

B = {
    "schema": 1,
    "commit": "base",
    "duplication_percent": 3.4,
    "dead_code_total": 42,
    "complexity_threshold": 10,
    "functions_over_threshold": 57,
}


def R(
    dup=3.4,
    dead=42,
    over10=57,
    over7=100,
    thr=10,
    branch="main",
    cognitive=None,
    coverage=None,
):
    report = {
        "branch": branch,
        "commit": "abc1234",
        "duplication": None if dup is None else {"percent": dup},
        "dead_code": None if dead is None else {"total": dead},
        "complexity": {
            "threshold": thr,
            "functions_over_threshold": over10,
            "over": {"7": over7, "10": over10, "15": 1},
        },
    }
    if cognitive is not None:
        report["cognitive"] = cognitive
    if coverage is not None:
        report["coverage"] = coverage
    return report


def COG(thr=15, over=None, count=3):
    over = over or {"10": 8, "15": 3, "25": 1}
    return {
        "metric": "cognitive",
        "threshold": thr,
        "functions_over_threshold": count,
        "over": over,
    }


def COV(pct):
    return {"lines_percent": pct}


BN = {
    **B,
    "cognitive_threshold": 15,
    "cognitive_over_threshold": 3,
    "coverage_lines_percent": 70.0,
}


@pytest.mark.parametrize(
    "report,result",
    [
        (R(), "pass"),
        (R(dup=3.5), "pass"),
        (R(dup=3.51), "fail"),
        (R(dead=43), "fail"),
        (R(over10=58), "fail"),
        (R(dead=None), "pass"),
        (R(dup=None), "pass"),
    ],
)
def test_ratchet_table(report, result):
    assert check(report, B)["result"] == result


def test_ratchet_without_baseline_is_skipped():
    assert check(R(), None) == {
        "result": "skipped",
        "baseline_commit": None,
        "violations": [],
    }


def test_ratchet_compares_at_baseline_threshold():
    assert check(R(thr=7, over10=57, over7=500), B)["result"] == "pass"


def test_ratchet_compares_own_count_when_thresholds_match_outside_over_table():
    """Threshold 12 is not in the fixed `over` table; the report's own count is what counts."""
    base = {**B, "complexity_threshold": 12, "functions_over_threshold": 5}
    report = {
        **R(thr=12, over10=50),
        "complexity": {
            "threshold": 12,
            "functions_over_threshold": 50,
            "over": {"7": 100, "10": 60, "15": 1},
        },
    }
    res = check(report, base)
    assert res["result"] == "fail"
    assert res["violations"] == [
        {
            "field": "complexity.functions_over_threshold",
            "baseline": 5,
            "current": 50,
            "tolerance": 0,
        }
    ]


def test_violation_lists_field_values():
    v = check(R(dead=45), B)["violations"]
    assert v == [
        {"field": "dead_code.total", "baseline": 42, "current": 45, "tolerance": 0}
    ]
    assert check(R(), B)["baseline_commit"] == "base"


def test_null_complexity_and_null_baseline_metric_skip_rows():
    r = R(over10=999)
    r["complexity"] = None
    assert check(r, B)["result"] == "pass"
    assert check(R(dead=999), {**B, "dead_code_total": None})["result"] == "pass"


def test_unknown_baseline_threshold_skips_complexity_with_note(capsys):
    res = check(R(over10=999), {**B, "complexity_threshold": 12})
    assert res["result"] == "pass"
    assert "12" in capsys.readouterr().err


def test_can_tighten_only_when_strictly_better():
    assert can_tighten(R(dead=41), B) and not can_tighten(R(), B)
    assert can_tighten(R(dup=3.2), B)
    assert not can_tighten(R(dup=3.35), B)  # within tolerance
    assert can_tighten(R(over10=50), B)
    assert not can_tighten(R(dead=None), B)  # only rows present in both


def test_make_baseline_shape_and_nulls():
    now = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    assert make_baseline(R(), now) == {
        "schema": 1,
        "recorded_at": "2026-11-02T10:00:00Z",
        "commit": "abc1234",
        "duplication_percent": 3.4,
        "dead_code_total": 42,
        "complexity_threshold": 10,
        "functions_over_threshold": 57,
        "cognitive_threshold": None,
        "cognitive_over_threshold": None,
        "coverage_lines_percent": None,
        "crap_threshold": 30,
        "crap_over_threshold": None,
    }
    b = make_baseline(R(dup=None, dead=None), now)
    assert b["duplication_percent"] is None and b["dead_code_total"] is None


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_text(json.dumps(data))
    return str(p)


def test_cli_ratchet_exit_codes(tmp_path, capsys):
    base = _write(tmp_path, "b.json", B)
    ok = _write(tmp_path, "ok.json", R())
    bad = _write(tmp_path, "bad.json", R(dead=45))
    assert main(["ratchet", "--baseline", base, "--report", ok]) == 0
    assert main(["ratchet", "--baseline", base, "--report", bad]) == 1
    out = capsys.readouterr().out
    assert "dead_code.total" in out and "fail" in out
    assert (
        main(["ratchet", "--baseline", str(tmp_path / "none.json"), "--report", ok])
        == 0
    )
    assert "skipped" in capsys.readouterr().out
    assert (
        main(["ratchet", "--baseline", base, "--report", str(tmp_path / "none.json")])
        == 2
    )
    old = _write(tmp_path, "old.json", {**B, "schema": 2})
    assert main(["ratchet", "--baseline", old, "--report", ok]) == 2


def test_cli_tighten_hint_only_on_main(tmp_path, capsys):
    base = _write(tmp_path, "b.json", B)
    better = _write(tmp_path, "m.json", R(dead=10))
    other = _write(tmp_path, "o.json", R(dead=10, branch="feat/x"))
    main(["ratchet", "--baseline", base, "--report", better])
    assert (
        f"quality-report baseline --from {better} > .quality-baseline.json"
        in capsys.readouterr().out
    )
    main(["ratchet", "--baseline", base, "--report", other])
    assert "tightened" not in capsys.readouterr().out


def test_cli_baseline_prints_json(tmp_path, capsys):
    rep = _write(tmp_path, "r.json", R())
    assert main(["baseline", "--from", rep]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == 1 and out["commit"] == "abc1234"
    assert out["recorded_at"].endswith("Z")


def test_cognitive_rise_fails():
    res = check(R(cognitive=COG(count=4)), BN)
    assert res["result"] == "fail"
    assert res["violations"] == [
        {
            "field": "cognitive.functions_over_threshold",
            "baseline": 3,
            "current": 4,
            "tolerance": 0,
        }
    ]


def test_cognitive_same_passes():
    assert check(R(cognitive=COG(count=3), coverage=COV(70.0)), BN)["result"] == "pass"


def test_cognitive_threshold_mismatch_reads_over():
    base = {**BN, "cognitive_threshold": 10, "cognitive_over_threshold": 8}
    assert check(R(cognitive=COG(thr=15, count=3)), base)["result"] == "pass"
    worse = COG(thr=15, count=3, over={"10": 9, "15": 3, "25": 1})
    res = check(R(cognitive=worse), base)
    assert res["result"] == "fail"
    assert res["violations"][0]["current"] == 9


def test_cognitive_threshold_mismatch_without_over_entry_is_skipped(capsys):
    base = {**BN, "cognitive_threshold": 12, "cognitive_over_threshold": 0}
    assert check(R(cognitive=COG(thr=15, count=99)), base)["result"] == "pass"
    assert "cognitive" in capsys.readouterr().err


def test_coverage_drop_beyond_tolerance_fails():
    res = check(R(coverage=COV(69.89)), BN)
    assert res["result"] == "fail"
    assert res["violations"] == [
        {
            "field": "coverage.lines_percent",
            "baseline": 70.0,
            "current": 69.89,
            "tolerance": 0.1,
        }
    ]


def test_coverage_drop_within_tolerance_passes():
    assert check(R(coverage=COV(69.9)), BN)["result"] == "pass"


def test_coverage_rise_passes_and_can_tighten():
    report = R(coverage=COV(71.0))
    assert check(report, BN)["result"] == "pass"
    assert can_tighten(report, BN)


def test_coverage_within_tolerance_does_not_tighten():
    assert not can_tighten(R(coverage=COV(70.05)), BN)


def test_cognitive_drop_can_tighten():
    assert can_tighten(R(cognitive=COG(count=2)), BN)


def test_old_baseline_ignores_new_rows():
    terrible = R(cognitive=COG(count=9999), coverage=COV(0.0))
    assert check(terrible, B) == check(R(), B)
    assert can_tighten(terrible, B) == can_tighten(R(), B)


def test_make_baseline_includes_new_keys():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = make_baseline(R(cognitive=COG(count=3), coverage=COV(70.0)), now)
    assert base["cognitive_threshold"] == 15
    assert base["cognitive_over_threshold"] == 3
    assert base["coverage_lines_percent"] == 70.0
    empty = make_baseline(R(), now)
    assert empty["cognitive_threshold"] is None
    assert empty["cognitive_over_threshold"] is None
    assert empty["coverage_lines_percent"] is None


def test_make_baseline_key_order_and_independent_nulls():
    now = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
    full = make_baseline(R(cognitive=COG(count=3), coverage=COV(70.0)), now)
    assert list(full) == [
        "schema",
        "recorded_at",
        "commit",
        "duplication_percent",
        "dead_code_total",
        "complexity_threshold",
        "functions_over_threshold",
        "cognitive_threshold",
        "cognitive_over_threshold",
        "coverage_lines_percent",
        "crap_threshold",
        "crap_over_threshold",
    ]
    report = R(cognitive=COG(count=3), coverage=COV(70.0))
    del report["complexity"]  # a missing section is null, like a None one
    del report["duplication"]
    report["dead_code"] = None
    partial = make_baseline(report, now)
    assert partial["complexity_threshold"] is None
    assert partial["functions_over_threshold"] is None
    assert partial["duplication_percent"] is None
    assert partial["dead_code_total"] is None
    assert partial["cognitive_over_threshold"] == 3
    assert partial["coverage_lines_percent"] == 70.0
    assert list(partial) == list(full)


def test_make_baseline_recorded_at_is_utc():
    from datetime import timedelta, timezone

    now = datetime(2026, 1, 1, 1, 30, tzinfo=timezone(timedelta(hours=3)))
    assert make_baseline(R(), now)["recorded_at"] == "2025-12-31T22:30:00Z"


def GAP(over=2, thr=30):
    return {"metric": "crap", "threshold": thr, "functions_over_threshold": over}


def _with_gap(report, gap):
    return {**report, "test_gap": gap}


BC = {**B, "crap_threshold": 30, "crap_over_threshold": 2}


def test_crap_rise_fails():
    out = check(_with_gap(R(), GAP(over=3)), BC)
    assert out["result"] == "fail"
    assert out["violations"] == [
        {
            "field": "test_gap.functions_over_threshold",
            "baseline": 2,
            "current": 3,
            "tolerance": 0,
        }
    ]


def test_crap_same_passes_and_drop_tightens():
    assert check(_with_gap(R(), GAP(over=2)), BC)["result"] == "pass"
    assert not can_tighten(_with_gap(R(), GAP(over=2)), BC)
    assert can_tighten(_with_gap(R(), GAP(over=1)), BC)


def test_crap_skipped_when_missing_in_baseline_or_report():
    assert check(_with_gap(R(), GAP(over=99)), B)["result"] == "pass"
    assert check(_with_gap(R(), None), BC)["result"] == "pass"
    assert check(R(), BC)["result"] == "pass"
    assert not can_tighten(_with_gap(R(), None), BC)


def test_crap_threshold_mismatch_is_skipped(capsys):
    assert check(_with_gap(R(), GAP(over=99, thr=25)), BC)["result"] == "pass"
    assert "CRAP" in capsys.readouterr().err


def test_make_baseline_includes_crap_fields():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = make_baseline(_with_gap(R(), GAP(over=4, thr=25)), now)
    assert base["crap_threshold"] == 25
    assert base["crap_over_threshold"] == 4


def _run_tight(tmp_path, capsys, report, baseline=B):
    base = _write(tmp_path, "b.json", baseline)
    rep = _write(tmp_path, "r.json", report)
    code = main(["ratchet", "--baseline", base, "--report", rep, "--require-tight"])
    return code, capsys.readouterr().out


def test_require_tight_fails_with_json_when_improved(tmp_path, capsys):
    code, out = _run_tight(tmp_path, capsys, R(dead=10, branch="feat/x"))
    assert code == 1
    assert "dead_code.total: baseline 42, current 10" in out
    assert ".quality-baseline.json in this same PR" in out
    body = out.split("----- BEGIN .quality-baseline.json -----\n")[1].split(
        "\n----- END"
    )[0]
    assert json.loads(body)["dead_code_total"] == 10


def test_require_tight_passes_when_equal_or_within_tolerance(tmp_path, capsys):
    code, out = _run_tight(tmp_path, capsys, R())
    assert code == 0 and "BEGIN" not in out
    code, out = _run_tight(tmp_path, capsys, R(dup=3.35))
    assert code == 0 and "BEGIN" not in out


def test_require_tight_reports_violations_first(tmp_path, capsys):
    code, out = _run_tight(tmp_path, capsys, R(dead=50, dup=1.0))
    assert code == 1
    assert "dead_code.total: 50 is worse" in out and "ratchet: fail" in out
    assert "BEGIN" not in out


def test_require_tight_without_baseline_passes(tmp_path, capsys):
    rep = _write(tmp_path, "r.json", R())
    args = ["ratchet", "--baseline", str(tmp_path / "x.json"), "--report", rep]
    assert main([*args, "--require-tight"]) == 0


def test_tighten_never_loosens_within_tolerance_fields():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    base = {**BN, "coverage_lines_percent": 94.42, "duplication_percent": 0.5}
    report = R(dup=0.58, dead=10, cognitive=COG(count=3), coverage=COV(94.35))
    out = tighten(report, base, now)
    assert out["coverage_lines_percent"] == 94.42  # worse within tolerance: keep old
    assert out["duplication_percent"] == 0.5
    assert out["dead_code_total"] == 10  # improved: take new
    assert out["commit"] == "abc1234" and out["recorded_at"] == "2026-01-01T00:00:00Z"


def test_tighten_takes_better_coverage_and_adds_new_fields():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    report = _with_gap(R(coverage=COV(80.0)), GAP(over=1))
    out = tighten(report, BN, now)
    assert out["coverage_lines_percent"] == 80.0
    assert out["crap_over_threshold"] == 1 and out["crap_threshold"] == 30


def test_tighten_threshold_change_takes_report_value():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    out = tighten(R(thr=7, over7=100, over10=100), B, now)
    assert out["complexity_threshold"] == 7
    assert out["functions_over_threshold"] == 100


def test_tighten_skips_null_report_fields():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    out = tighten(R(dead=None), B, now)
    assert out["dead_code_total"] is None


def test_require_tight_json_keeps_old_value_within_tolerance(tmp_path, capsys):
    base = {**B, "duplication_percent": 0.5}
    code, out = _run_tight(tmp_path, capsys, R(dup=0.58, dead=10), base)
    body = out.split("----- BEGIN .quality-baseline.json -----\n")[1].split(
        "\n----- END"
    )[0]
    assert code == 1
    assert json.loads(body)["duplication_percent"] == 0.5
    assert json.loads(body)["dead_code_total"] == 10
