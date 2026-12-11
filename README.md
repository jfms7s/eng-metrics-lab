# eng-metrics-lab

`quality-report` measures code duplication, dead code, and cyclomatic and cognitive complexity for a repository in CI and emits a JSON report.

Since 0.3.0 it also reports:

- **Cognitive complexity** per function, next to cyclomatic.
- **Coverage** from fragments the test step writes to `.quality/` (`coverage-ts*.lcov`, `coverage-rust*.lcov`, `coverage-py*.lcov`, `coverage-go*.out`). It is null unless every expected language has a fragment.
- **Test gap**: functions whose CRAP score (complexity weighted by missing coverage) is over the threshold.
- **`details.json`**: the per-function detail behind those numbers.
- **`quality-report feedback`**: an advisory summary of what a change made worse; it always exits 0.

Since 0.3.1:

- **Rust coverage is production code only.** Lines inside `#[cfg(test)]` items and test functions (`#[test]`, `#[tokio::test]`, ...), modules declared from test code, and files under a crate's `tests/` are left out of coverage and the test gap. `coverage.test_lines_excluded` says how many instrumented lines that removed.
- **`.quality.yml` `languages:`** adds languages that no manifest reveals (scripts CI runs without a `pyproject.toml` or `package.json`), for example `languages: [python]`. The report lists them in `declared_languages`.

Since 0.3.2:

- **Test files are left out of the test gap for every language.** Functions in test files are not scored, and they no longer count as lacking coverage data, so a runner that leaves its tests out (vitest, pytest with `--cov=src`) doesn't look misconfigured. `test_gap.functions_in_test_files` counts them. A test file is one named like a test (`*.test.*` and `*.spec.*` for JS/TS, `test_*.py`, `*_test.py` and `conftest.py`, `*_test.go`) or under a test directory (`test/`, `tests/`, `__tests__/` and `__mocks__/` for JS/TS, `test/` and `tests/` for Python, `testdata/` for Go). Rust test code is still found by the 0.3.1 source scan.
- **Generated protobuf code is excluded by default**, by its generators' file names: `*.pb.go`, `*.pb.gw.go`, `*_pb.ts`, `*_pb.js`, `*_pb2.py`, `*_pb2_grpc.py`. Other generated code (a `gen/` directory, say) goes in the repo's `.quality.yml` `exclude`.

Since 0.4.0:

- **`quality-collector hotspots`** stores each repo's churn × complexity per file for the week (below). The `quality-report` CLI is unchanged.

Since 0.5.0:

- **The ratchet gates CRAP too.** `test_gap.functions_over_threshold` (functions with CRAP over 30) may not rise above the baseline's `crap_over_threshold`. A baseline without the key, or a report with `test_gap: null`, skips the row. The baseline stays `schema: 1`; older tool versions ignore the new keys (`crap_threshold`, `crap_over_threshold`).
- **`quality-report ratchet --require-tight`** also fails when any metric is strictly better than the baseline (beyond its tolerance: 0.1 for duplication and coverage, 0 for counts). It lists the improved fields and prints the full new baseline JSON between `----- BEGIN .quality-baseline.json -----` and `----- END .quality-baseline.json -----` markers, to be committed as `.quality-baseline.json` in the same PR. Violations (worse) are reported first and fail as before. Without the flag nothing changes. The GitHub action sets it on pull requests by default (`require-tight: auto`).

## Hotspots (`quality-collector hotspots`)

Run weekly by the homelab collector. For each repo in `QUALITY_HOTSPOT_REPOS` (comma-separated, owner `QUALITY_GITHUB_OWNER`) it makes a blob-less clone of the default branch with `GITHUB_TOKEN` (sent as an HTTP header, never in a URL or argument), then:

- **churn**: non-merge commits touching the file in the last 90 days. Bot and release-automation authors are dropped; author names and e-mails are never stored or printed.
- **fix_commits**: those commits whose subject is a Conventional Commits `fix`. Null for the whole repo when under half of its commits in the window follow Conventional Commits.
- **complexity** and **nloc**: lizard's cyclomatic complexity and NLOC summed over the file's functions, with the same excludes as the report (defaults plus the repo's `.quality.yml`). Test code is left out by the test gap's rules (test files, Rust integration tests and `#[cfg(test)]` code): a fix usually adds a test, so test files would rank on the fixes themselves. Files lizard doesn't parse are skipped, so YAML- or HCL-only repos get no rows.
- **score** = (churn / max churn) × (complexity / max complexity), maxima over the parsed files; **rank** orders every file with churn.

Rows go to the `hotspots` table under the week's Monday (UTC), replacing that repo's rows for the week. A repo that can't be cloned or measured keeps its earlier weeks and makes the run exit 1.

## Tests

```bash
uv venv --python 3.11 .venv
uv pip install -e '.[dev]'
.venv/bin/pytest -m "not tools and not db"
```

## Image dependencies

The image pins what it can, so a rebuild gets the same base images and Python and npm packages. The Debian packages it installs with apt (git, ca-certificates, curl) are not pinned: they come from the current bookworm repositories and can change between rebuilds.

- **Base images** are pinned by the digest of their multi-arch index (`image:tag@sha256:…`). Get a new one with `skopeo inspect --format '{{.Digest}}' docker://docker.io/library/<image>:<tag>`.
- **Python packages** (quality-report's dependencies, lizard, vulture, deptry, setuptools to build the project) are listed in `docker/requirements.in` and locked with hashes in `docker/requirements.txt`, installed with `pip install --require-hashes`; quality-report itself goes in with `--no-deps`, and `pip check` fails the build if `pyproject.toml` needs a package the lock lacks. `pip check` doesn't check extras, though: a lock that kept `psycopg` but lost `psycopg-binary` would pass it, and only the CI image job's tests, which import psycopg inside the image, would catch it. After changing `docker/requirements.in` or the dependencies in `pyproject.toml`, regenerate the lock:

  ```bash
  cd docker && uv pip compile --universal --python-version 3.13 --generate-hashes requirements.in -o requirements.txt
  ```

- **jscpd** comes from `docker/package.json` and `docker/package-lock.json`, installed with `npm ci`. Regenerate the lock with `cd docker && npm install --package-lock-only`.

Dependabot (`.github/dependabot.yml`) proposes weekly grouped updates for the base images, both locks, `pyproject.toml` and the GitHub Actions. `.quality.yml` excludes `docker/`, so the locks don't count as a project in the repo's own report.

## Mutation testing

[mutmut](https://github.com/boxed/mutmut) 3.10.0 (in the `dev` extra) mutates the library code and runs the tests against each mutant:

```bash
TMPDIR=$HOME/.cache/mutation-tmp bash scripts/ci/mutation.sh   # full run + score check, about 5 minutes
bash scripts/ci/mutation.sh 'collector.github.*'                # only the mutants matching a glob
.venv/bin/mutmut show <mutant name>                             # one mutant's diff
.venv/bin/mutmut browse                                         # inspect results interactively
```

- **Scope** (`[tool.mutmut]` in `pyproject.toml`): `quality_report/` and `collector/`, except `quality_report/cli.py` (the `quality-report` entry point: argparse and the subcommands' wiring) and `collector/migrate.py` (its only tests need a Postgres). `collector/main.py` stays in, as it holds the collect loop and the trust checks; its argument parser shows up among the survivors. `action/` is a composite action (YAML), not Python.
- **Tests:** the suite CI's test job runs, `-m "not tools and not db"`. The tests fake GitHub with `responses`, clone only local paths and replace the database connection, and the script unsets `GITHUB_TOKEN` and every `QUALITY_*` variable, so no mutant reaches GitHub or a database (a local run without network access logged no connection attempt).
- **Baseline (2026-12-06):** 4533 mutants, 3705 killed, 12 timeouts, 774 survived, 42 with no tests, score **82.0%** = (killed + timeout + suspicious + segfault) / (those + survived + no tests); under 5 minutes locally with 2 workers. The 42 untested mutants are `report.run_and_print` (only called by the CLI), `store.insert_report` and `hotspots.store_hotspots` (db tests only). The score is a lower bound: the `tools` and `db` tests are left out of the run, and they kill some survivors (in `measure_repo`, `run_lizard`, `run_jscpd`, `parse_log`, `report_row` and the like). Confirm a survivor against those tests before writing a test for it.
- **Threshold:** 77 (`MUTATION_THRESHOLD` in `scripts/ci/mutation.sh`); the run fails below it.
- **CI:** `.github/workflows/mutation.yml`, weekly (`27 3 * * 3`) and on manual dispatch, never on a push or pull request (mutmut has no diff mode) and not a required check. It uploads the `mutation-report` artifact (`mutmut-cicd-stats.json`, `mutmut-results.txt`) for 14 days. Locally the report lands in `reports/mutation/` and the mutated tree in `mutants/`; both are git-ignored.
- **Equivalent mutants:** when a surviving mutant cannot change behaviour, mark the line with `# pragma: no mutate` and a reason, e.g. `_check_trusted(repo, artifact)  # pragma: no mutate: repo is unused without a report` (`# pragma: no mutate block` on a `def` skips the whole function).
