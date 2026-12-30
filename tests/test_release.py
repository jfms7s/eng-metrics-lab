"""The action's default image is the release it ships with, and the release checks that."""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
IMAGE = "ghcr.io/jfms7s/quality-report"


def _version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["project"]["version"]


def _preflight_scripts() -> list[str]:
    """The Python heredocs of release.yml's preflight job."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    runs = [s.get("run", "") for s in workflow["jobs"]["preflight"]["steps"]]
    return [
        m[1]
        for r in runs
        if (m := re.search(r"<<'PY'\n(.*?)\nPY$", r, re.DOTALL | re.MULTILINE))
    ]


def _preflight(tmp_path: Path, image: str) -> list[subprocess.CompletedProcess]:
    """Run the preflight checks for a v1.2.3 tag of a repo whose action defaults to `image`."""
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n')
    action = (ROOT / "action/action.yml").read_text()
    action = action.replace(f"{IMAGE}:{_version()}", image)
    (tmp_path / "action").mkdir()
    (tmp_path / "action/action.yml").write_text(action)
    return [
        subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env={"GITHUB_REF_NAME": "v1.2.3"},
            capture_output=True,
            text=True,
            check=False,
        )
        for script in _preflight_scripts()
    ]


def test_action_defaults_to_the_packaged_version():
    action = yaml.safe_load((ROOT / "action/action.yml").read_text())
    assert action["inputs"]["image"]["default"] == f"{IMAGE}:{_version()}"


def test_release_check_passes_when_default_image_matches(tmp_path):
    results = _preflight(tmp_path, f"{IMAGE}:1.2.3")
    assert [r.returncode for r in results] == [0] * len(results)


@pytest.mark.parametrize("image", [f"{IMAGE}:v0", f"{IMAGE}:1.2.2"])
def test_release_check_fails_when_default_image_differs(tmp_path, image):
    failed = [r for r in _preflight(tmp_path, image) if r.returncode != 0]
    assert len(failed) == 1
    assert "action/action.yml" in failed[0].stderr
