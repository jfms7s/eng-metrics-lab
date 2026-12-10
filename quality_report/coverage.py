"""Line and branch coverage from the test step's fragments in `.quality/` (spec section 4).

Each language's fragments are parsed, their paths normalised to repo-relative files,
and merged by max hits. Coverage is None (with a warning) unless every expected
language has a usable fragment with at least one instrumented line naming a repo file.
Rust test code (`#[cfg(test)]` items, `#[test]` functions, `tests/`) is left out, so
the total is over production code only.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from quality_report.detect import is_excluded, language_of
from quality_report.rusttests import RustTestCode, find_rust_test_code
from quality_report.tools import warn

FRAGMENT_DIR = ".quality"
HOST_WORKSPACE_VARS = ("QUALITY_HOST_WORKSPACE", "CI_WORKSPACE")


@dataclass
class FileCoverage:
    lines: dict[int, int] = field(default_factory=dict)
    """Hit count per instrumented line."""
    branches: dict[str, int] = field(default_factory=dict)
    """Hit count per branch, keyed `line,block,branch`."""

    def merge(self, other: FileCoverage) -> None:
        """Fold `other` in, keeping the max hits per line and per branch."""
        _merge_max(self.lines, other.lines)
        _merge_max(self.branches, other.branches)


@dataclass
class CoverageData:
    files: dict[str, FileCoverage]
    languages: list[str]
    untested_languages: list[str]
    branch_languages: list[str]
    unmatched_files: int
    test_files: set[str] = field(default_factory=set)
    """Files that are test code: their functions are neither scored nor counted."""
    test_lines_excluded: int | None = None
    """Instrumented Rust lines left out as test code; None when Rust is not covered."""


def _merge_max(into: dict, hits: Mapping) -> None:
    for key, count in hits.items():
        into[key] = max(into.get(key, count), count)


def _merge_file(files: dict[str, FileCoverage], path: str, cov: FileCoverage) -> None:
    files.setdefault(path, FileCoverage()).merge(cov)


def _hits(value: str) -> int:
    """An lcov hit count; `-` (never evaluated) is 0. Raises ValueError if malformed."""
    return 0 if value == "-" else int(value)


def _add_da(current: FileCoverage, value: str) -> None:
    """Fold a `DA:line,hits[,checksum]` record into `current`, keeping the max."""
    fields = value.split(",")
    line = int(fields[0])
    current.lines[line] = max(current.lines.get(line, 0), int(fields[1]))


def _add_brda(current: FileCoverage, value: str) -> None:
    """Fold a `BRDA:line,block,branch,taken` record into `current`, keeping the max."""
    # lcov 2.x may name the branch with an expression that contains commas, so only
    # the last field splits.
    key, _, taken = value.rpartition(",")
    if key.count(",") < 2:
        raise ValueError("expected line,block,branch,taken")
    current.branches[key] = max(current.branches.get(key, 0), _hits(taken))


_LCOV_RECORDS: dict[str, Callable[[FileCoverage, str], None]] = {
    "DA": _add_da,
    "BRDA": _add_brda,
}


def _add_lcov_record(
    current: FileCoverage | None, tag: str, value: str, number: int
) -> None:
    """Apply one `DA`/`BRDA` record to the open SF record; ValueError if malformed."""
    if current is None:
        raise ValueError(f"lcov line {number}: {tag} outside an SF record")
    try:
        _LCOV_RECORDS[tag](current, value)
    except (IndexError, ValueError) as exc:
        raise ValueError(f"lcov line {number}: bad {tag} record ({exc})") from exc


def parse_lcov(text: str) -> dict[str, FileCoverage]:
    """Files to coverage from `SF`, `DA` and `BRDA` records; repeated files merge by max.

    Summary and function records (`LF`, `LH`, `BRF`, `FN`, ...) are ignored: totals are
    recomputed from the records. Raises ValueError on a malformed record.
    """
    files: dict[str, FileCoverage] = {}
    current: FileCoverage | None = None
    source = ""
    for number, line in enumerate(text.splitlines(), start=1):
        tag, _, value = line.strip().partition(":")
        if tag == "SF":
            if current is not None:
                raise ValueError(f"lcov line {number}: SF before end_of_record")
            source, current = value, FileCoverage()
        elif tag == "end_of_record":
            if current is not None:
                _merge_file(files, source, current)
            current = None
        elif tag in _LCOV_RECORDS:
            _add_lcov_record(current, tag, value, number)
    if current is not None:
        raise ValueError("lcov ends inside an SF record (no end_of_record)")
    return files


_GO_BLOCK = re.compile(
    r"^(?P<file>.+):(?P<start>\d+)\.\d+,(?P<end>\d+)\.\d+ (?P<stmts>\d+) (?P<count>\d+)$"
)


def parse_go_coverprofile(text: str) -> dict[str, FileCoverage]:
    """Files to line coverage from `go test -coverprofile` blocks; no branch data.

    A line's hits are the max over the blocks covering it, so blocks repeated by
    `-coverpkg` merge correctly. Blocks with no statements are skipped. Raises
    ValueError on a malformed block.
    """
    files: dict[str, FileCoverage] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("mode:"):
            continue
        match = _GO_BLOCK.match(line)
        if match is None:
            raise ValueError(f"coverprofile line {number}: bad block {line!r}")
        if int(match["stmts"]) == 0:
            continue
        count = int(match["count"])
        block = {n: count for n in range(int(match["start"]), int(match["end"]) + 1)}
        _merge_file(files, match["file"], FileCoverage(lines=block))
    return files


_GO_MODULE = re.compile(r"^module\s+\"?([^\s\"]+)\"?")


def _go_ignores(name: str) -> bool:
    """Directories the go tool skips for `./...` (and that hold test fixtures)."""
    return name == "testdata" or name.startswith((".", "_"))


def _module_path(go_mod: Path) -> str | None:
    for line in go_mod.read_text(errors="replace").splitlines():
        match = _GO_MODULE.match(line.strip())
        if match:
            return match[1]
    return None


def _prune_go_dirs(rel_root: Path, dirs: list[str], exclude: list[str]) -> None:
    """Narrow `dirs` (in place, sorted) to those `go` would walk and the report keeps."""
    dirs[:] = sorted(
        d for d in dirs if not _go_ignores(d) and not is_excluded(rel_root / d, exclude)
    )


def _find_go_modules(repo: Path, exclude: list[str]) -> dict[str, list[str]]:
    """Module path to the repo-relative directories of the go.mod files declaring it."""
    found: dict[str, list[str]] = {}
    for root, dirs, names in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        _prune_go_dirs(rel_root, dirs, exclude)
        if "go.mod" not in names or is_excluded(rel_root / "go.mod", exclude):
            continue
        module = _module_path(Path(root) / "go.mod")
        if module is not None:
            directory = "" if rel_root == Path() else rel_root.as_posix()
            found.setdefault(module, []).append(directory)
    return found


def go_module_roots(repo: Path, exclude: list[str]) -> dict[str, str]:
    """Module path to repo-relative directory (`""` for the root) for every go.mod.

    A module path declared by more than one go.mod is ambiguous: it is left out (with
    a warning), so its files come out unmatched instead of mapped to a guess.
    """
    roots: dict[str, str] = {}
    for module, directories in _find_go_modules(repo, exclude).items():
        if len(directories) > 1:
            listed = ", ".join(d or "." for d in directories)
            warn(
                f"Go module {module} is declared in several go.mod files ({listed}); "
                "its coverage paths stay unmatched"
            )
            continue
        roots[module] = directories[0]
    return roots


def _inside(rel: str) -> str | None:
    """`rel` with `.`/`..` collapsed, or None if it is empty or leaves the root."""
    clean = posixpath.normpath(rel)
    if clean in (".", "..") or clean.startswith(("../", "/")):
        return None
    return clean


def _under(path: str, root: str) -> str | None:
    """`path` relative to `root` (whole components only), or None if not under it."""
    try:
        rel = PurePosixPath(posixpath.normpath(path)).relative_to(
            posixpath.normpath(root)
        )
    except ValueError:
        return None
    return _inside(rel.as_posix())


def _go_module(rel: str, go_modules: Mapping[str, str]) -> str | None:
    """The module `rel` is an import path under (the longest match), or None."""
    for module in sorted(go_modules, key=len, reverse=True):
        if rel.startswith(module + "/"):
            return module
    return None


def _go_candidates(raw: str, go_modules: Mapping[str, str]) -> Iterator[str]:
    """The one reading of a Go import path: its module's directory plus the rest."""
    rel = _inside(raw)
    module = None if rel is None else _go_module(rel, go_modules)
    if module is None:
        return
    mapped = _inside(posixpath.join(go_modules[module], rel[len(module) + 1 :]))
    if mapped is not None:
        yield mapped


def _absolute_candidates(raw: str, repo: Path, prefixes: list[str]) -> Iterator[str]:
    """Readings of an absolute path under the repo root, then under each prefix."""
    for root in (str(repo.absolute()), str(repo.resolve()), *prefixes):
        rel = _under(raw, root) if root else None
        if rel is not None:
            yield rel


def _candidates(
    raw: str,
    repo: Path,
    prefixes: list[str],
    go_modules: Mapping[str, str],
    *,
    go: bool,
) -> Iterator[str]:
    """Repo-relative readings of a coverage path, in the spec's normalisation order.

    A Go coverprofile path (`go`) is an import path: it has a reading only through
    a module in `go_modules`, never as a literal relative or absolute path.
    """
    if go:
        yield from _go_candidates(raw, go_modules)
    elif raw.startswith("/"):
        yield from _absolute_candidates(raw, repo, prefixes)
    else:
        rel = _inside(raw)
        if rel is not None:
            yield rel


def normalize_path(
    raw: str,
    repo: Path,
    prefixes: list[str],
    go_modules: dict[str, str],
    *,
    go: bool = False,
) -> str | None:
    """The repo-relative POSIX path a coverage path names, or None if no repo file matches.

    A path under a module in `go_modules` is a Go import path, read only as that
    module's directory plus the rest (its literal reading may name an unrelated repo
    file: module `app` in server/, a repo dir app/). Any other path is tried in order:
    relative to the repo root (`./` stripped); absolute under the repo root, then under
    each of `prefixes`. Only a path naming an existing file inside the repo matches.

    `go=True` marks a Go coverprofile path: it matches only through a module, so one
    under no module in `go_modules` (an ambiguous, excluded or skipped go.mod, a
    dependency) is unmatched and is never read as a literal repo path.
    """
    if not go:
        rel = _inside(raw)
        go = rel is not None and _go_module(rel, go_modules) is not None
    for rel in _candidates(raw, repo, prefixes, go_modules, go=go):
        if (repo / rel).is_file():
            return rel
    return None


def _excluded_elsewhere(
    raw: str,
    language: str,
    repo: Path,
    prefixes: list[str],
    go_modules: Mapping[str, str],
    exclude: list[str],
) -> bool:
    """True if an unmatched path would be excluded had its file been present here.

    Build output and dependencies (`dist/`, `node_modules`) are often absent where the
    report runs; they are excluded, not unmatched. Go paths are import paths, so a
    Go path under no known module has no reading to judge: it stays unmatched.
    """
    readings = _candidates(raw, repo, prefixes, go_modules, go=language == "go")
    return any(is_excluded(Path(rel), exclude) for rel in readings)


Parser = Callable[[str], dict[str, FileCoverage]]

FRAGMENTS: dict[str, tuple[str, Parser]] = {
    "typescript": ("coverage-ts*.lcov", parse_lcov),
    "rust": ("coverage-rust*.lcov", parse_lcov),
    "python": ("coverage-py*.lcov", parse_lcov),
    "go": ("coverage-go*.out", parse_go_coverprofile),
}


def _read_language(repo: Path, language: str) -> dict[str, FileCoverage] | None:
    """The merged raw-path coverage of one language's fragments; None (with a warning)
    if it has no fragment, an unreadable or malformed one, or no file records at all."""
    pattern, parse = FRAGMENTS[language]
    paths = sorted((repo / FRAGMENT_DIR).glob(pattern))
    if not paths:
        warn(
            f"{language} expected but {FRAGMENT_DIR}/{pattern} is missing; coverage null"
        )
        return None
    merged: dict[str, FileCoverage] = {}
    for path in paths:
        try:
            parsed = parse(path.read_text())
        except (OSError, ValueError) as exc:
            warn(f"{FRAGMENT_DIR}/{path.name} is unreadable ({exc}); coverage null")
            return None
        for raw, cov in parsed.items():
            _merge_file(merged, raw, cov)
    if not merged:
        warn(f"{language} coverage fragments hold no file records; coverage null")
        return None
    return merged


def _match_language(
    language: str,
    data: dict[str, FileCoverage],
    repo: Path,
    prefixes: list[str],
    modules: Mapping[str, str],
    exclude: list[str],
    files: dict[str, FileCoverage],
    unmatched: set[str],
) -> bool:
    """Fold one language's raw-path coverage into `files`, collecting `unmatched` paths.

    Returns whether any instrumented line of the language matched a kept repo file.
    """
    matched_lines = False
    for raw, cov in data.items():
        rel = normalize_path(raw, repo, prefixes, modules, go=language == "go")
        if rel is None:
            if not _excluded_elsewhere(raw, language, repo, prefixes, modules, exclude):
                unmatched.add(raw)
        elif not is_excluded(Path(rel), exclude):
            _merge_file(files, rel, cov)
            matched_lines = matched_lines or bool(cov.lines)
    return matched_lines


def _warn_unmatched(unmatched: set[str]) -> None:
    """Say how many coverage paths named no repo file, if any."""
    if unmatched:
        warn(
            f"{len(unmatched)} coverage file(s) name no file in the repo; "
            "counted in coverage.unmatched_files"
        )


def _warn_silent(silent: list[str]) -> None:
    """Say which languages matched no instrumented line.

    Such a language would leave a total over the other languages while still listing
    it: a plausible wrong number, so the caller nulls the coverage.
    """
    for language in silent:
        warn(
            f"{language} coverage matched no file in the repo "
            "(no instrumented line); coverage null"
        )


def _read_languages(
    repo: Path, covered: list[str]
) -> dict[str, dict[str, FileCoverage]] | None:
    """Every covered language's raw coverage; None if any has no usable fragment.

    All languages are read (so each warns) before the verdict.
    """
    per_language = {lang: _read_language(repo, lang) for lang in covered}
    if any(data is None for data in per_language.values()):
        return None
    return per_language


def _split_languages(
    languages: list[str], expected: list[str] | None
) -> tuple[list[str], list[str]]:
    """The detected languages expected to have coverage, and the rest."""
    covered = [lang for lang in languages if expected is None or lang in expected]
    return covered, [lang for lang in languages if lang not in covered]


def _path_prefixes(repo: Path, env: Mapping[str, str]) -> list[str]:
    """Absolute roots a coverage path may sit under: the repo and any host workspace."""
    prefixes = [str(repo.resolve())] + [env.get(var, "") for var in HOST_WORKSPACE_VARS]
    return [p for p in prefixes if p]


def load_coverage(
    repo: Path,
    languages: list[str],
    expected: list[str] | None,
    exclude: list[str],
    env: Mapping[str, str],
) -> CoverageData | None:
    """Coverage over the expected languages, keyed by repo-relative path.

    Expected languages are `languages` (the detected ones) narrowed by `expected`
    (`.quality.yml` `coverage_languages`) when set; the rest are `untested_languages`.
    Excluded paths are dropped silently; paths naming no repo file are counted as
    unmatched. Returns None (with a warning) when an expected language has no usable
    fragment, when nothing is expected, or when no instrumented line of some expected
    language matched a repo file.
    """
    covered, untested = _split_languages(languages, expected)
    if not covered:
        warn("no language is expected to have coverage; coverage null")
        return None

    per_language = _read_languages(repo, covered)
    if per_language is None:
        return None

    prefixes = _path_prefixes(repo, env)
    go_modules = go_module_roots(repo, exclude) if "go" in covered else {}

    files: dict[str, FileCoverage] = {}
    unmatched: set[str] = set()
    silent: list[str] = []
    for language, data in per_language.items():
        modules = go_modules if language == "go" else {}
        if not _match_language(
            language, data, repo, prefixes, modules, exclude, files, unmatched
        ):
            silent.append(language)
    test_files: set[str] = set()
    test_lines_excluded = None
    if "rust" in covered:
        test_files, test_lines_excluded = _drop_rust_test_code(files, repo, exclude)

    _warn_unmatched(unmatched)
    _warn_silent(silent)
    if silent:
        return None
    return CoverageData(
        files=files,
        languages=covered,
        untested_languages=untested,
        branch_languages=_branch_languages(per_language),
        unmatched_files=len(unmatched),
        test_files=test_files,
        test_lines_excluded=test_lines_excluded,
    )


def _branch_languages(per_language: Mapping[str, dict[str, FileCoverage]]) -> list[str]:
    """The languages whose fragments carry any branch data, in `per_language` order."""
    return [
        lang
        for lang, data in per_language.items()
        if any(cov.branches for cov in data.values())
    ]


def _strip_test_lines(cov: FileCoverage, path: str, test_code: RustTestCode) -> int:
    """Remove the test lines (and branches on them) of one file; return lines removed."""
    test_lines = {n for n in cov.lines if test_code.is_test_line(path, n)}
    cov.lines = {n: h for n, h in cov.lines.items() if n not in test_lines}
    test_line_keys = {str(n) for n in test_lines}
    cov.branches = {
        key: hits
        for key, hits in cov.branches.items()
        if key.split(",", 1)[0].strip() not in test_line_keys
    }
    return len(test_lines)


def _drop_rust_test_code(
    files: dict[str, FileCoverage], repo: Path, exclude: list[str]
) -> tuple[set[str], int]:
    """Remove Rust test code from `files` in place (ruling R35).

    Test files go entirely; test lines (and the branches on them) go from the other
    Rust files. Returns the test files found in the repo and the instrumented lines
    removed.
    """
    test_code = find_rust_test_code(repo, exclude)
    removed = 0
    for path in [p for p in files if language_of(p) == "rust"]:
        if path in test_code.files:
            removed += len(files.pop(path).lines)
        else:
            removed += _strip_test_lines(files[path], path, test_code)
    return test_code.files, removed


def _percent(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 2) if whole else None


def _count_hit(hits: list[int]) -> int:
    """How many of `hits` are above zero."""
    return sum(1 for h in hits if h > 0)


def summarize_coverage(data: CoverageData | None) -> dict | None:
    """The report's `coverage` block; branches are over `branch_languages` (None if none)."""
    if data is None:
        return None
    lines = [hits for cov in data.files.values() for hits in cov.lines.values()]
    branches = [hits for cov in data.files.values() for hits in cov.branches.values()]
    lines_covered = _count_hit(lines)
    branches_percent = (
        _percent(_count_hit(branches), len(branches)) if data.branch_languages else None
    )
    block = {
        "lines_percent": _percent(lines_covered, len(lines)),
        "lines_covered": lines_covered,
        "lines_total": len(lines),
        "branches_percent": branches_percent,
        "branch_languages": data.branch_languages,
        "languages": data.languages,
        "untested_languages": data.untested_languages,
        "unmatched_files": data.unmatched_files,
    }
    if data.test_lines_excluded is not None:
        block["test_lines_excluded"] = data.test_lines_excluded
    return block
