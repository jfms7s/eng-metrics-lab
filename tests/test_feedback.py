import json
import subprocess
from pathlib import Path

from quality_report.cli import main
from quality_report.feedback import changed_files, render_feedback

REPORT = {
    "schema": 1,
    "duplication": {"percent": 2.5},
    "dead_code": {"total": 4},
    "complexity": {"functions_over_threshold": 3},
    "cognitive": None,
    "coverage": {"lines_percent": 81.2},
    "test_gap": {"functions_over_threshold": 1},
    "ratchet": {
        "result": "fail",
        "baseline_commit": "abc",
        "violations": [
            {
                "field": "complexity.functions_over_threshold",
                "baseline": 1,
                "current": 3,
                "tolerance": 0,
            },
        ],
    },
}


def _fn(file: str, value: int) -> dict:
    return {"file": file, "function": "f", "line": 1, "value": value}


DETAILS = {
    "schema": 1,
    "complexity": [_fn("a.py", 30), _fn("b.py", 20), _fn("c.py", 12)],
    "cognitive": [],
    "test_gap": [{**_fn("a.py", 99), "coverage": 0.1}],
    "duplication": [
        {
            "a": {"file": "x.py", "start": 1, "end": 9},
            "b": {"file": "y.py", "start": 2, "end": 10},
        }
    ],
}


def test_render_headline_and_ratchet():
    out = render_feedback(REPORT, None, None)
    lines = out.splitlines()
    assert lines[0] == "### quality-report"
    assert "cognitive over n/a" in out
    assert "coverage 81.2%" in out
    assert "ratchet: fail" in out
    assert "- complexity.functions_over_threshold: 3 is worse than baseline 1" in out


def test_render_filters_to_changed_files():
    out = render_feedback(REPORT, DETAILS, {"b.py", "y.py"})
    assert "b.py" in out
    assert "a.py" not in out
    assert "c.py" not in out
    assert "x.py:1-9" in out  # either clone side counts


def test_render_caps_items():
    # max_items=2 -> a budget of max(1, 2 // 4) == 1 item per section
    out = render_feedback(REPORT, DETAILS, None, max_items=2)
    assert out.count("\n- `") == 3  # one each: complexity, test gap, duplication
    assert "`a.py:1` f (30" in out and "`b.py:1`" not in out
    assert out.count("… and") == 1  # only complexity (3 offenders) exceeds its budget
    assert "… and 2 more" in out


def test_render_budget_is_per_section():
    complexity = [_fn(f"c{i:02}.py", 100 - i) for i in range(30)]
    cognitive = [_fn(f"g{i}.py", 50 - i) for i in range(3)]
    details = {**DETAILS, "complexity": complexity, "cognitive": cognitive}
    out = render_feedback(REPORT, details, None, max_items=20)
    assert "`c04.py:1`" in out and "`c05.py:1`" not in out
    assert "… and 25 more" in out
    assert out.count("`g") == 3  # all cognitive offenders are listed


def _write(tmp_path: Path, details: dict | None = DETAILS) -> list[str]:
    (tmp_path / "report.json").write_text(json.dumps(REPORT))
    args = ["--report", str(tmp_path / "report.json")]
    if details is not None:
        (tmp_path / "details.json").write_text(json.dumps(details))
    return [*args, "--details", str(tmp_path / "details.json")]


def test_feedback_falls_back_when_git_fails(tmp_path, monkeypatch, capsys):
    args = _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert main(["feedback", *args, "--base", "nosuchref"]) == 0
    captured = capsys.readouterr()
    assert "warning" in captured.err
    for name in ("a.py", "b.py", "c.py", "x.py"):
        assert name in captured.out


def test_feedback_without_details_file(tmp_path, capsys):
    args = _write(tmp_path, None)
    assert main(["feedback", *args]) == 0
    out = capsys.readouterr().out
    assert "ratchet: fail" in out
    assert "**" not in out


def test_feedback_missing_report_still_exits_zero(tmp_path, capsys):
    assert main(["feedback", "--report", str(tmp_path / "nope.json")]) == 0
    assert "cannot read report" in capsys.readouterr().err


def test_render_headline_carries_each_number():
    report = {
        "duplication": {"percent": 2.5},
        "dead_code": {"total": 4},
        "complexity": {"functions_over_threshold": 3},
        "cognitive": {"functions_over_threshold": 5},
        "coverage": {"lines_percent": 81.2},
        "test_gap": {"functions_over_threshold": 1},
    }
    headline = render_feedback(report, None, None).splitlines()[2]
    assert set(headline.split(" | ")) == {
        "duplication 2.5%",
        "dead code 4",
        "cyclomatic over 3",
        "cognitive over 5",
        "coverage 81.2%",
        "CRAP over 1",
    }


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(f"{name}\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)


def _branched_repo(tmp_path: Path, monkeypatch) -> Path:
    """A repo on a branch one commit ahead of `main`, which has since moved on."""
    # Never read the developer's own git config.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _commit(tmp_path, "base.py")
    _git(tmp_path, "checkout", "-q", "-b", "topic")
    _commit(tmp_path, "topic.py")
    _git(tmp_path, "checkout", "-q", "main")
    _commit(tmp_path, "main_only.py")
    _git(tmp_path, "checkout", "-q", "topic")
    return tmp_path


def test_changed_files_lists_changes_since_the_merge_base(tmp_path, monkeypatch):
    repo = _branched_repo(tmp_path, monkeypatch)
    (repo / "base.py").write_text("edited, not committed\n")
    assert changed_files(repo, "main") == {"base.py", "topic.py"}


def test_changed_files_is_none_when_git_fails(tmp_path, monkeypatch, capsys):
    repo = _branched_repo(tmp_path, monkeypatch)
    assert changed_files(repo, "nosuchref") is None
    assert "git merge-base nosuchref HEAD failed" in capsys.readouterr().err
