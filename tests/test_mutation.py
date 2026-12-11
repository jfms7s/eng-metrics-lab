import json
from decimal import Decimal
from pathlib import Path

import pytest

from quality_report.mutation import (
    Counts,
    MutationParseError,
    parse_mutmut,
    parse_stryker,
    score,
)

FIX = Path(__file__).parent / "fixtures" / "mutation"


def load(rel):
    return json.loads((FIX / rel).read_text())


def _stryker(*statuses):
    mutants = [{"id": str(i), "status": s} for i, s in enumerate(statuses)]
    return {"schemaVersion": "1", "files": {"a.ts": {"mutants": mutants}}}


def _mutmut(**overrides):
    keys = (
        "killed",
        "suspicious",
        "segfault",
        "timeout",
        "survived",
        "no_tests",
        "skipped",
    )
    return dict.fromkeys(keys, 0) | overrides


def test_score_rule_rounds_half_up():
    assert score(Counts(caught=1, missed=15)) == Decimal(
        "6.3"
    )  # 6.25: half up, not 6.2
    assert score(Counts(caught=2, missed=1)) == Decimal("66.7")
    assert score(
        Counts(caught=1, timeout=1, missed=1, no_coverage=1, excluded=50)
    ) == Decimal("50.0")


def test_score_is_none_without_scored_mutants():
    assert score(Counts()) is None and score(Counts(excluded=3)) is None


def test_counts_add_and_total():
    assert Counts(1, 2, 3, 4, 5) + Counts(1, 1, 1, 1, 1) == Counts(2, 3, 4, 5, 6)
    assert Counts(1, 2, 3, 4, 5).total == 15


def test_mutmut_kafka_web_artifact_matches_readme_score():
    c = parse_mutmut(load("mutmut/mutmut-cicd-stats.json"))
    assert c == Counts(caught=3190, timeout=12, missed=584)
    assert score(c) == Decimal("84.6")


def test_mutmut_mapping():
    data = {
        "killed": 5,
        "suspicious": 1,
        "segfault": 1,
        "timeout": 2,
        "survived": 3,
        "no_tests": 4,
        "skipped": 6,
        "total": 99,
        "check_was_interrupted_by_user": 0,
    }
    assert parse_mutmut(data) == Counts(
        caught=7, timeout=2, missed=3, no_coverage=4, excluded=6
    )


def test_mutmut_unknown_count_is_excluded_with_a_warning(capsys):
    assert parse_mutmut(_mutmut(caught_by_type_check=2)) == Counts(excluded=2)
    assert "'caught_by_type_check'" in capsys.readouterr().err


def test_stryker_servarr_mcp_artifact():
    c = parse_stryker(load("stryker/mutation.json"))
    assert c == Counts(
        caught=3856, timeout=5, missed=898, no_coverage=162, excluded=151
    )
    assert score(c) == Decimal("78.5")


def test_servarr_mcp_readme_baseline():
    assert score(
        Counts(caught=3096, timeout=5, missed=728, no_coverage=124, excluded=108)
    ) == Decimal("78.4")


def test_stryker_compile_and_runtime_errors_are_excluded():
    data = _stryker(
        "Killed",
        "Timeout",
        "Survived",
        "NoCoverage",
        "Ignored",
        "CompileError",
        "RuntimeError",
    )
    assert parse_stryker(data) == Counts(
        caught=1, timeout=1, missed=1, no_coverage=1, excluded=3
    )


def test_stryker_sums_across_files():
    data = _stryker("Killed")
    data["files"]["b.ts"] = {"mutants": [{"status": "Killed"}, {"status": "Survived"}]}
    assert parse_stryker(data) == Counts(caught=2, missed=1)


def test_unknown_status_is_excluded_with_a_warning(capsys):
    assert parse_stryker(
        {"schemaVersion": "1", "files": {"a.ts": {"mutants": [{"status": "Pending"}]}}}
    ) == Counts(excluded=1)
    assert "'Pending'" in capsys.readouterr().err


def test_unknown_status_warns_once_cut_to_40_characters(capsys):
    long_status = "X" * 100
    assert parse_stryker(_stryker(long_status, long_status)) == Counts(excluded=2)
    err = capsys.readouterr().err
    assert err.count("warning") == 1
    assert repr(long_status)[:40] in err and repr(long_status)[:41] not in err


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"files": []},
        {"schemaVersion": "1", "files": {"a": {"mutants": [{"status": 3}]}}},
        {"schemaVersion": "1", "files": {"a": []}},
        {"schemaVersion": "1", "files": {"a": {"mutants": {}}}},
        {"schemaVersion": "1", "files": {"a": {"mutants": ["Killed"]}}},
    ],
)
def test_stryker_wrong_shape_raises(data):
    with pytest.raises(MutationParseError):
        parse_stryker(data)


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"killed": "7", "survived": 1},
        {"survived": 1},
        _mutmut(killed="7"),
        _mutmut(skipped=True),
        _mutmut(no_tests=-1),
        _mutmut(caught_by_type_check=None),
    ],
)
def test_mutmut_wrong_shape_raises(data):
    with pytest.raises(MutationParseError):
        parse_mutmut(data)


def test_parse_error_is_a_value_error_without_file_content():
    with pytest.raises(ValueError) as e:
        parse_mutmut({"killed": "secret-source-line", "survived": 1})
    assert "secret-source-line" not in str(e.value)
