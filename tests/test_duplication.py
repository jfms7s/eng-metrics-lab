import shutil
import subprocess
from pathlib import Path

import pytest

from quality_report import duplication
from quality_report.config import DEFAULT_EXCLUDES
from quality_report.duplication import (
    duplication_formats,
    jscpd_ignore_globs,
    parse_jscpd_clones,
    parse_jscpd_report,
    run_jscpd,
)


def test_parse_jscpd_report_totals():
    d = parse_jscpd_report(Path("tests/fixtures/jscpd-sample.json"), 50)
    assert set(d) == {"percent", "duplicated_lines", "clones", "min_tokens"}
    assert d["min_tokens"] == 50 and isinstance(d["percent"], float)
    assert d["clones"] >= 1 and d["duplicated_lines"] > 0


def test_parse_jscpd_missing_or_invalid_is_none(tmp_path, capsys):
    assert parse_jscpd_report(tmp_path / "nope.json", 50) is None
    (tmp_path / "bad.json").write_text("{")
    assert parse_jscpd_report(tmp_path / "bad.json", 50) is None
    (tmp_path / "empty.json").write_text("{}")
    assert parse_jscpd_report(tmp_path / "empty.json", 50) is None
    assert capsys.readouterr().err.count("quality-report: warning:") == 3


def test_ignore_globs_cover_top_level_and_nested():
    globs = jscpd_ignore_globs(
        ["node_modules", "*.d.ts", "go.sum", "**/migrations/**", ".quality"]
    )
    assert {
        "**/node_modules/**",
        "**/*.d.ts",
        "**/go.sum",
        "**/migrations/**",
        "**/.quality/**",
    } <= set(globs)


def test_ignore_globs_accept_all_defaults():
    assert len(jscpd_ignore_globs(list(DEFAULT_EXCLUDES))) >= len(DEFAULT_EXCLUDES)


def test_run_jscpd_missing_warns_and_returns_none(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert run_jscpd(tmp_path, [], 50, tmp_path / "out", ["typescript"]) is None
    assert capsys.readouterr().err.startswith("quality-report: warning:")


@pytest.mark.tools
@pytest.mark.skipif(shutil.which("jscpd") is None, reason="jscpd not installed")
def test_run_jscpd_honours_excludes(tmp_path):
    body = "\n".join(
        f"function f{i}(a, b) {{ const x = a + b * {i}; if (x > 3) {{ return x - a; }} return x + b; }}"
        for i in range(40)
    )
    repo = tmp_path / "repo"
    for rel in [
        "src/a.ts",
        "node_modules/x/b.ts",
        "sub/node_modules/c.ts",
        "types.d.ts",
        "package-lock.json",
    ]:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body + "\n")
    report = run_jscpd(
        repo, list(DEFAULT_EXCLUDES), 50, tmp_path / "out", ["typescript"]
    )
    assert report is not None
    assert parse_jscpd_report(report, 50)["clones"] == 0  # only src/a.ts survives

    (repo / "src" / "b.ts").write_text(body + "\n")
    report = run_jscpd(
        repo, list(DEFAULT_EXCLUDES), 50, tmp_path / "out2", ["typescript"]
    )
    assert parse_jscpd_report(report, 50)["clones"] == 1


def test_run_jscpd_lifts_size_cap_but_not_clone_length(monkeypatch, tmp_path):
    """Large files stay in the figure: `--max-size` is raised and `--max-lines` is never passed.

    In jscpd 5 `--max-lines` caps a clone's length, so passing it would drop long clones.
    """
    seen: list[list[str]] = []

    def fake_run_tool(cmd, **_):
        seen.append(cmd)
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / "out" / duplication.REPORT_NAME).write_text("{}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(duplication, "run_tool", fake_run_tool)
    assert run_jscpd(tmp_path, [], 50, tmp_path / "out", ["python"]) is not None
    (cmd,) = seen
    assert cmd[cmd.index("--max-size") + 1] == duplication.MAX_FILE_SIZE == "5mb"
    assert "--max-lines" not in cmd and "-x" not in cmd
    # No excludes: no `--ignore ""`, which jscpd 5 reads as "ignore every file".
    assert "--ignore" not in cmd

    seen.clear()
    run_jscpd(tmp_path, ["node_modules"], 50, tmp_path / "out", ["python"])
    (cmd,) = seen
    assert cmd[cmd.index("--ignore") + 1] == "**/node_modules/**,**/node_modules"


@pytest.mark.tools
@pytest.mark.skipif(shutil.which("jscpd") is None, reason="jscpd not installed")
def test_run_jscpd_measures_files_over_1000_lines(tmp_path):
    """jscpd 4.x skipped files over 1000 lines by default; a clone in one must still count."""
    block = "\n".join(
        f"def helper_{i}(a, b):\n    total = a * {i} + b\n    if total > {i}:\n"
        f"        return total - b * {i}\n    return total + a"
        for i in range(12)
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("big_a.py", "big_b.py"):
        padding = "\n".join(f"{name[:-3]}_{k} = {k}" for k in range(1200))
        (repo / name).write_text(f"{padding}\n{block}\n")
    report = run_jscpd(repo, list(DEFAULT_EXCLUDES), 50, tmp_path / "out", ["python"])
    assert report is not None
    summary = parse_jscpd_report(report, 50)
    assert summary["clones"] >= 1 and summary["duplicated_lines"] >= 50
    pairs = {(c["a"]["file"], c["b"]["file"]) for c in parse_jscpd_clones(report, repo)}
    assert pairs == {("big_a.py", "big_b.py")}


def test_duplication_formats_derived_from_languages():
    assert duplication_formats(["typescript"], None) == [
        "typescript",
        "javascript",
        "tsx",
        "jsx",
    ]
    assert duplication_formats(["go", "python", "rust"], None) == [
        "go",
        "python",
        "rust",
    ]
    assert duplication_formats([], None) == []


def test_duplication_formats_override_wins():
    assert duplication_formats(["typescript"], ["sql"]) == ["sql"]
    assert duplication_formats([], ["yaml"]) == ["yaml"]
    assert duplication_formats(["rust"], []) == []
