from pathlib import Path

import pytest

from quality_report.config import DEFAULT_EXCLUDES, load_config
from quality_report.detect import is_excluded


def test_load_config_defaults_when_no_file(tmp_path):
    c = load_config(tmp_path)
    assert c.complexity_threshold == 10 and c.duplication_min_tokens == 50
    assert set(DEFAULT_EXCLUDES) <= set(c.exclude)


def test_load_config_merges_repo_excludes(tmp_path):
    (tmp_path / ".quality.yml").write_text(
        'exclude: ["**/generated/**"]\ncomplexity_threshold: 7\n'
    )
    c = load_config(tmp_path)
    assert "**/generated/**" in c.exclude and "node_modules" in c.exclude
    assert c.complexity_threshold == 7


def test_load_config_rejects_unknown_key(tmp_path):
    (tmp_path / ".quality.yml").write_text("complexity: 7\n")
    with pytest.raises(ValueError, match="complexity"):
        load_config(tmp_path)


def test_duplication_formats_default_none_and_override(tmp_path):
    assert load_config(tmp_path).duplication_formats is None
    (tmp_path / ".quality.yml").write_text("duplication_formats: [typescript, sql]\n")
    assert load_config(tmp_path).duplication_formats == ["typescript", "sql"]


@pytest.mark.parametrize("value", ["typescript", "[1, 2]", "{a: b}"])
def test_duplication_formats_must_be_list_of_strings(tmp_path, value):
    (tmp_path / ".quality.yml").write_text(f"duplication_formats: {value}\n")
    with pytest.raises(TypeError, match="duplication_formats"):
        load_config(tmp_path)


def test_config_cognitive_threshold(tmp_path):
    assert load_config(tmp_path).cognitive_threshold == 15
    (tmp_path / ".quality.yml").write_text("cognitive_threshold: 20\n")
    assert load_config(tmp_path).cognitive_threshold == 20


def test_languages_default_none_and_declared(tmp_path):
    assert load_config(tmp_path).languages is None
    (tmp_path / ".quality.yml").write_text("languages: [python]\n")
    assert load_config(tmp_path).languages == ["python"]


@pytest.mark.parametrize(
    ("value", "error"),
    [("python", TypeError), ("[1]", TypeError), ("[javascript]", ValueError)],
)
def test_languages_must_be_known_language_names(tmp_path, value, error):
    (tmp_path / ".quality.yml").write_text(f"languages: {value}\n")
    with pytest.raises(error, match="languages"):
        load_config(tmp_path)


def test_coverage_languages_still_validated(tmp_path):
    (tmp_path / ".quality.yml").write_text("coverage_languages: [cobol]\n")
    with pytest.raises(ValueError, match="unknown coverage_languages: cobol"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "path",
    [
        "server/internal/gen/obsync/v1/obsync.pb.go",
        "api/v1/service_grpc.pb.go",
        "api/v1/service.pb.gw.go",
        "plugin/src/gen/obsync/v1/obsync_pb.ts",
        "web/src/proto/user_pb.js",
        "app/proto/user_pb2.py",
        "app/proto/user_pb2_grpc.py",
    ],
)
def test_default_excludes_cover_protobuf_output(path):
    assert is_excluded(Path(path), list(DEFAULT_EXCLUDES))


@pytest.mark.parametrize(
    "path",
    [
        # Hand-written code beside generated code, and directories merely named gen.
        "server/internal/gen/obsync/v1/roundtrip_test.go",
        "cmd/gen/main.go",
        "src/pb.ts",
        "src/pub.go",
        "app/proto/client.py",
    ],
)
def test_default_excludes_keep_hand_written_code(path):
    assert not is_excluded(Path(path), list(DEFAULT_EXCLUDES))


def test_load_config_empty_file_means_defaults(tmp_path):
    (tmp_path / ".quality.yml").write_text("")
    c = load_config(tmp_path)
    assert c.exclude == list(DEFAULT_EXCLUDES)
    assert (c.complexity_threshold, c.cognitive_threshold) == (10, 15)
    assert c.duplication_min_tokens == 50
    assert c.duplication_formats is None
    assert c.coverage_languages is None and c.languages is None


def test_load_config_reads_explicit_path_instead_of_repo_file(tmp_path):
    (tmp_path / ".quality.yml").write_text("complexity_threshold: 3\n")
    other = tmp_path / "other.yml"
    other.write_text("complexity_threshold: 8\n")
    assert load_config(tmp_path, other).complexity_threshold == 8
    assert load_config(tmp_path, tmp_path / "absent.yml").complexity_threshold == 10


def test_load_config_top_level_must_be_mapping(tmp_path):
    (tmp_path / ".quality.yml").write_text("- a\n- b\n")
    with pytest.raises(ValueError) as exc:
        load_config(tmp_path)
    assert (
        str(exc.value)
        == f"{tmp_path / '.quality.yml'}: expected a mapping at top level"
    )


def test_load_config_unknown_keys_are_sorted_in_message(tmp_path):
    (tmp_path / ".quality.yml").write_text(
        "zeta: 1\nalpha: 2\ncomplexity_threshold: 3\n"
    )
    with pytest.raises(ValueError) as exc:
        load_config(tmp_path)
    assert str(exc.value) == f"{tmp_path / '.quality.yml'}: unknown key(s): alpha, zeta"


@pytest.mark.parametrize("value", ["foo", "{a: b}", "3"])
def test_load_config_exclude_must_be_list(tmp_path, value):
    (tmp_path / ".quality.yml").write_text(f"exclude: {value}\n")
    with pytest.raises(TypeError) as exc:
        load_config(tmp_path)
    assert str(exc.value) == f"{tmp_path / '.quality.yml'}: 'exclude' must be a list"


def test_load_config_exclude_null_or_empty_is_just_defaults(tmp_path):
    for body in ("exclude:\n", "exclude: []\n"):
        (tmp_path / ".quality.yml").write_text(body)
        assert load_config(tmp_path).exclude == list(DEFAULT_EXCLUDES)


def test_load_config_exclude_appends_extras_after_defaults_without_duplicates(
    tmp_path,
):
    (tmp_path / ".quality.yml").write_text("exclude: [zzz, dist, aaa, zzz]\n")
    assert load_config(tmp_path).exclude == [*DEFAULT_EXCLUDES, "zzz", "aaa", "zzz"]


def test_duplication_formats_error_message_and_empty_list(tmp_path):
    (tmp_path / ".quality.yml").write_text("duplication_formats: oops\n")
    with pytest.raises(TypeError) as exc:
        load_config(tmp_path)
    assert (
        str(exc.value)
        == f"{tmp_path / '.quality.yml'}: 'duplication_formats' must be a list of strings"
    )
    (tmp_path / ".quality.yml").write_text("duplication_formats: []\n")
    assert load_config(tmp_path).duplication_formats == []


def test_load_config_numeric_options_are_coerced_to_int(tmp_path):
    (tmp_path / ".quality.yml").write_text(
        'complexity_threshold: "12"\ncognitive_threshold: 20.0\nduplication_min_tokens: 80\n'
    )
    c = load_config(tmp_path)
    assert (c.complexity_threshold, c.cognitive_threshold) == (12, 20)
    assert c.duplication_min_tokens == 80
    (tmp_path / ".quality.yml").write_text("complexity_threshold: high\n")
    with pytest.raises(ValueError):
        load_config(tmp_path)


def test_load_config_language_list_messages(tmp_path):
    cfg = tmp_path / ".quality.yml"
    cfg.write_text("coverage_languages: [python, go]\nlanguages: [rust]\n")
    c = load_config(tmp_path)
    assert c.coverage_languages == ["python", "go"] and c.languages == ["rust"]
    cfg.write_text("languages: oops\n")
    with pytest.raises(TypeError) as exc:
        load_config(tmp_path)
    assert str(exc.value) == f"{cfg}: 'languages' must be a list of strings"
    cfg.write_text("languages: [cobol, basic]\n")
    with pytest.raises(ValueError) as exc:
        load_config(tmp_path)
    assert str(exc.value).startswith(f"{cfg}: unknown languages: basic, cobol (known: ")


def test_load_config_validation_order(tmp_path):
    # Unknown keys are reported before type errors; exclude before formats before languages.
    cfg = tmp_path / ".quality.yml"
    cfg.write_text("bogus: 1\nexclude: x\n")
    with pytest.raises(ValueError, match="unknown key"):
        load_config(tmp_path)
    cfg.write_text("exclude: x\nduplication_formats: y\nlanguages: z\n")
    with pytest.raises(TypeError, match="'exclude'"):
        load_config(tmp_path)
    cfg.write_text("duplication_formats: y\nlanguages: z\ncoverage_languages: q\n")
    with pytest.raises(TypeError, match="'duplication_formats'"):
        load_config(tmp_path)
    cfg.write_text("languages: z\ncoverage_languages: q\n")
    with pytest.raises(TypeError, match="'coverage_languages'"):
        load_config(tmp_path)
