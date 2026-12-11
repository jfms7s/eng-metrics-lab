import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path, PurePosixPath

import pytest

from quality_report.mutation import (
    RESULT_FILES,
    SUMMARY_SCHEMA,
    TOOLS,
    Counts,
    MutationParseError,
    Part,
    build_summary,
    detect_tool,
    find_result_files,
    load_part,
    parse_cargo_mutants,
    parse_gremlins,
    parse_mutmut,
    parse_result,
    parse_stryker,
    result_file_tool,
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
        "total": 22,
        "check_was_interrupted_by_user": 0,
    }
    assert parse_mutmut(data) == Counts(
        caught=7, timeout=2, missed=3, no_coverage=4, excluded=6
    )


def test_mutmut_total_beyond_the_listed_statuses_is_excluded():
    # mutmut's `total` also counts not_checked and caught_by_type_check mutants, which the
    # stats file doesn't list: they are excluded, so our total matches mutmut's.
    c = parse_mutmut(_mutmut(killed=5, survived=3, skipped=1, total=12))
    assert c == Counts(caught=5, missed=3, excluded=4)
    assert c.total == 12


@pytest.mark.parametrize("total", [None, "12", 12.0, True, 3])
def test_mutmut_total_missing_odd_or_short_changes_nothing(total):
    data = _mutmut(killed=5, survived=3, skipped=1)
    if total is not None:
        data["total"] = total
    assert parse_mutmut(data) == Counts(caught=5, missed=3, excluded=1)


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


def _cargo(*summaries):
    outcomes = [{"scenario": "Baseline", "summary": "Success"}]
    outcomes += [
        {"scenario": {"Mutant": {"name": "m"}}, "summary": s} for s in summaries
    ]
    return {"total_mutants": len(summaries), "outcomes": outcomes}


def _gremlins(*statuses):
    mutations = [{"type": "CONDITIONALS_NEGATION", "status": s} for s in statuses]
    return {
        "test_efficacy": 0,
        "files": [{"file_name": "a.go", "mutations": mutations}],
    }


def test_cargo_mutants_padel_score_two_crates_match_readme():
    server = parse_cargo_mutants(load("cargo-mutants/server/mutants.out/outcomes.json"))
    scoring = parse_cargo_mutants(
        load("cargo-mutants/scoring/mutants.out/outcomes.json")
    )
    assert server == Counts(caught=41, timeout=2, missed=1, excluded=2)
    assert scoring == Counts(caught=190, missed=7, excluded=28)
    # README: 231 caught, 2 timeout, 8 missed, 30 unviable
    assert score(server + scoring) == Decimal("96.7")


def test_cargo_baseline_outcome_is_not_a_mutant():
    data = {
        "total_mutants": 1,
        "outcomes": [
            {"scenario": "Baseline", "summary": "Success"},
            {"scenario": {"Mutant": {"name": "m"}}, "summary": "CaughtMutant"},
        ],
    }
    assert parse_cargo_mutants(data) == Counts(caught=1)


def test_cargo_mapping():
    data = _cargo("CaughtMutant", "Timeout", "MissedMutant", "Unviable", "Unviable")
    assert parse_cargo_mutants(data) == Counts(
        caught=1, timeout=1, missed=1, excluded=2
    )


def test_cargo_unknown_summary_is_excluded_with_a_warning(capsys):
    assert parse_cargo_mutants(_cargo("Success")) == Counts(excluded=1)
    assert "'Success'" in capsys.readouterr().err


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"total_mutants": 0},
        {"total_mutants": 0, "outcomes": {}},
        {"total_mutants": 1, "outcomes": ["CaughtMutant"]},
        {"total_mutants": 1, "outcomes": [{"scenario": "Baseline"}]},
        {"total_mutants": 1, "outcomes": [{"scenario": {}, "summary": 3}]},
    ],
)
def test_cargo_wrong_shape_raises(data):
    with pytest.raises(MutationParseError):
        parse_cargo_mutants(data)


def test_gremlins_obsidian_sync_artifact():
    c = parse_gremlins(load("gremlins/gremlins.json"))
    assert c == Counts(caught=678, timeout=4, missed=67, no_coverage=76)
    assert score(c) == Decimal("82.7")


def test_gremlins_readme_baseline_differs_from_efficacy():
    # README: efficacy 89.80 % = KILLED / (KILLED + LIVED). The common rule also
    # counts TIMED OUT and NOT COVERED.
    assert score(Counts(caught=669, timeout=4, missed=76, no_coverage=76)) == Decimal(
        "81.6"
    )


def test_gremlins_not_viable_and_skipped_are_excluded():
    data = _gremlins(
        "KILLED", "TIMED OUT", "LIVED", "NOT COVERED", "NOT VIABLE", "SKIPPED"
    )
    assert parse_gremlins(data) == Counts(
        caught=1, timeout=1, missed=1, no_coverage=1, excluded=2
    )


def test_gremlins_sums_across_files():
    data = _gremlins("KILLED")
    data["files"].append({"file_name": "b.go", "mutations": [{"status": "LIVED"}]})
    assert parse_gremlins(data) == Counts(caught=1, missed=1)


def test_gremlins_without_files_has_no_mutants():
    assert parse_gremlins({"test_efficacy": 0, "files": None}) == Counts()


def test_gremlins_unknown_status_is_excluded_with_a_warning(capsys):
    assert parse_gremlins(_gremlins("RUNNABLE")) == Counts(excluded=1)
    assert "'RUNNABLE'" in capsys.readouterr().err


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"test_efficacy": 0},
        {"test_efficacy": 0, "files": {}},
        {"test_efficacy": 0, "files": ["a.go"]},
        {"test_efficacy": 0, "files": [{"mutations": None}]},
        {"test_efficacy": 0, "files": [{"mutations": ["KILLED"]}]},
        {"test_efficacy": 0, "files": [{"mutations": [{"status": 1}]}]},
    ],
)
def test_gremlins_wrong_shape_raises(data):
    with pytest.raises(MutationParseError):
        parse_gremlins(data)


def test_tools_and_result_files():
    assert TOOLS == ("stryker", "mutmut", "cargo-mutants", "gremlins")
    assert RESULT_FILES == {
        "mutation.json": "stryker",
        "mutmut-cicd-stats.json": "mutmut",
        "outcomes.json": "cargo-mutants",
        "gremlins.json": "gremlins",
    }


@pytest.mark.parametrize(
    "rel,tool",
    [
        ("stryker/mutation.json", "stryker"),
        ("mutmut/mutmut-cicd-stats.json", "mutmut"),
        ("cargo-mutants/server/mutants.out/outcomes.json", "cargo-mutants"),
        ("gremlins/gremlins.json", "gremlins"),
    ],
)
def test_detect_tool(rel, tool):
    assert detect_tool(load(rel)) == tool


def test_detect_tool_gremlins_without_files():
    assert detect_tool({"test_efficacy": 0, "files": None}) == "gremlins"


@pytest.mark.parametrize(
    "data",
    [
        {"x": 1},
        [],
        None,
        {"schemaVersion": "1", "files": []},
        {"killed": True, "survived": 1},
        {"killed": "1", "survived": 1},
        {"outcomes": {}, "total_mutants": 1},
        {"outcomes": []},
        {"files": {}, "test_efficacy": 0},
        {"files": []},
    ],
)
def test_detect_tool_unknown(data):
    assert detect_tool(data) is None


def test_parse_result_auto_detects():
    tool, counts = parse_result(load("gremlins/gremlins.json"))
    assert tool == "gremlins" and counts.caught == 678


def test_parse_result_named_tool():
    data = _cargo("CaughtMutant")
    assert parse_result(data, "cargo-mutants") == ("cargo-mutants", Counts(caught=1))


def test_parse_result_auto_without_a_known_shape_raises():
    with pytest.raises(MutationParseError):
        parse_result({"x": 1})


def test_named_tool_on_wrong_file_raises():
    with pytest.raises(MutationParseError):
        parse_result(load("stryker/mutation.json"), "mutmut")


def test_unknown_tool_name_raises():
    with pytest.raises(MutationParseError):
        parse_result({}, "pitest")


def test_result_file_tool():
    assert (
        result_file_tool(PurePosixPath("pkg/reports/mutation/mutation.json"))
        == "stryker"
    )
    assert result_file_tool(PurePosixPath("mutmut-cicd-stats.json")) == "mutmut"
    assert result_file_tool(PurePosixPath("a/mutants.out/outcomes.json")) == (
        "cargo-mutants"
    )
    assert result_file_tool(PurePosixPath("gremlins.json")) == "gremlins"
    for other in (
        "reports/mutation/stryker-incremental.json",
        "mutants.out/mutants.json",
        "mutants.out.old/outcomes.json",
        "node_modules/x/mutation.json",
        ".git/mutation.json",
        "mutants.out/debug.log",
    ):
        assert result_file_tool(PurePosixPath(other)) is None


def _touch(path, text="{}"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_find_result_files(tmp_path):
    for rel in (
        "a/mutants.out/outcomes.json",
        "b/mutants.out/outcomes.json",
        "mutants.out.old/outcomes.json",
        "a/mutants.out/mutants.json",
        "reports/mutation/stryker-incremental.json",
        "node_modules/x/mutation.json",
        "service-stats.json",
    ):
        _touch(tmp_path / rel)
    assert find_result_files(
        [tmp_path, tmp_path / "service-stats.json", tmp_path / "missing.json"]
    ) == [
        tmp_path / "a/mutants.out/outcomes.json",
        tmp_path / "b/mutants.out/outcomes.json",
        tmp_path / "service-stats.json",
    ]


def test_find_result_files_de_duplicates(tmp_path):
    _touch(tmp_path / "gremlins.json")
    assert find_result_files(
        [tmp_path / "gremlins.json", tmp_path, tmp_path / "gremlins.json"]
    ) == [tmp_path / "gremlins.json"]


def test_find_result_files_nothing(tmp_path):
    assert find_result_files([tmp_path, tmp_path / "missing"]) == []


def test_find_result_files_warns_for_each_missing_path(tmp_path, capsys):
    _touch(tmp_path / "gremlins.json")
    missing = [tmp_path / "api" / "gremlins.json", tmp_path / "web"]
    assert find_result_files([tmp_path, *missing]) == [tmp_path / "gremlins.json"]
    assert capsys.readouterr().err.splitlines() == [
        f"quality-report: warning: {path} not found" for path in missing
    ]


def test_find_result_files_skips_stryker_sandbox(tmp_path):
    _touch(tmp_path / "reports/mutation/mutation.json")
    _touch(tmp_path / ".stryker-tmp/sandbox-1/reports/mutation/mutation.json")
    assert find_result_files([tmp_path]) == [
        tmp_path / "reports/mutation/mutation.json"
    ]
    assert result_file_tool(PurePosixPath(".stryker-tmp/s/mutation.json")) is None


def test_find_result_files_with_a_tool_searches_only_its_file_names(tmp_path):
    for rel in ("mutation.json", "mutants.out/outcomes.json", "named.json"):
        _touch(tmp_path / rel)
    paths = [tmp_path, tmp_path / "named.json"]
    assert find_result_files(paths, "stryker") == [
        tmp_path / "mutation.json",
        tmp_path / "named.json",  # named explicitly: kept whatever its name
    ]
    assert find_result_files(paths, "cargo-mutants") == [
        tmp_path / "mutants.out/outcomes.json",
        tmp_path / "named.json",
    ]
    assert find_result_files(paths, "gremlins") == [tmp_path / "named.json"]
    assert len(find_result_files(paths, "auto")) == 3


def test_load_part(tmp_path):
    path = tmp_path / "gremlins.json"
    path.write_text(json.dumps({"test_efficacy": 0, "files": None}))
    assert load_part(path) == Part(str(path), "gremlins", Counts())
    assert load_part(path, "gremlins").tool == "gremlins"


def test_load_part_invalid_json_names_the_path(tmp_path):
    path = tmp_path / "mutation.json"
    path.write_text('{"secret-source": ')
    with pytest.raises(MutationParseError) as e:
        load_part(path)
    assert str(path) in str(e.value) and "secret-source" not in str(e.value)


def test_load_part_deep_nesting_names_the_path(tmp_path):
    path = tmp_path / "mutation.json"
    path.write_text("[" * 200_000 + "]" * 200_000)
    with pytest.raises(MutationParseError) as e:
        load_part(path)
    assert str(path) in str(e.value)


def test_load_part_wrong_shape_names_the_path(tmp_path):
    path = tmp_path / "mutation.json"
    path.write_text('{"x": 1}')
    with pytest.raises(MutationParseError) as e:
        load_part(path)
    assert str(path) in str(e.value)


_CONTEXT = {
    "repo": "firstdime",
    "commit": "abc",
    "branch": "main",
    "ci_system": "woodpecker",
    "run_ref": "42",
    "ran_at": datetime(2026, 12, 12, 3, 0, tzinfo=UTC),
}


def test_build_summary_sums_packages():  # two Stryker parts, firstdime-style
    s = build_summary(
        [
            Part(
                "packages/a/reports/mutation/mutation.json",
                "stryker",
                Counts(caught=8, missed=2),
            ),
            Part(
                "packages/b/reports/mutation/mutation.json",
                "stryker",
                Counts(caught=1, timeout=1, no_coverage=1, excluded=4),
            ),
        ],
        **_CONTEXT,
    )
    assert s["schema"] == SUMMARY_SCHEMA == 1
    assert s["tool"] == "stryker" and s["run_ref"] == "42"
    assert (s["repo"], s["commit"], s["branch"], s["ci_system"]) == (
        "firstdime",
        "abc",
        "main",
        "woodpecker",
    )
    assert (
        s["caught"],
        s["timeout"],
        s["missed"],
        s["no_coverage"],
        s["excluded"],
        s["total"],
    ) == (9, 1, 2, 1, 4, 17)
    assert s["score"] == 76.9 and s["ran_at"] == "2026-12-12T03:00:00+00:00"
    assert s["parts"][1] == {
        "path": "packages/b/reports/mutation/mutation.json",
        "caught": 1,
        "timeout": 1,
        "missed": 0,
        "no_coverage": 1,
        "excluded": 4,
    }
    assert json.loads(json.dumps(s)) == s


def test_build_summary_ran_at_is_utc():
    later = datetime(2026, 12, 12, 4, 0, tzinfo=timezone(timedelta(hours=1)))
    s = build_summary(
        [Part("m.json", "mutmut", Counts(caught=1))],
        **(_CONTEXT | {"ran_at": later, "run_ref": None}),
    )
    assert s["ran_at"] == "2026-12-12T03:00:00+00:00" and s["run_ref"] is None


def test_build_summary_refuses_mixed_tools():
    parts = [
        Part("a/mutation.json", "stryker", Counts(caught=1)),
        Part("b/outcomes.json", "cargo-mutants", Counts(caught=1)),
    ]
    with pytest.raises(MutationParseError) as e:
        build_summary(parts, **_CONTEXT)
    assert "stryker" in str(e.value) and "cargo-mutants" in str(e.value)


def test_build_summary_refuses_no_scored_mutants():
    parts = [Part("gremlins.json", "gremlins", Counts(excluded=3))]
    with pytest.raises(MutationParseError):
        build_summary(parts, **_CONTEXT)


def test_build_summary_refuses_no_parts():
    with pytest.raises(MutationParseError):
        build_summary([], **_CONTEXT)
