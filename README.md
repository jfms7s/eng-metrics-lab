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

Since 0.6.0:

- **`quality-report mutation`** reads a mutation-test run's result files (Stryker, mutmut, cargo-mutants, Gremlins), prints one score on a common rule as JSON and, with `--store`, records it in the `mutation_runs` table (below). `quality-collector collect` does the same for the `mutation-report` artifacts of the GitHub repos in `QUALITY_MUTATION_REPOS`.

Since 0.7.0:

- **Duplication covers files of any length.** The image ships jscpd 5 (was 4.3.0). jscpd 4.3.0 skipped files over 1000 lines, so the biggest files had no duplication figure, and a file growing past 1000 lines moved the percentage with no code duplicated or removed. jscpd 5 has no line cap, and quality-report raises its file-size cap from 1 MB to 5 MB. **Every repo's duplication figure shifts** when it moves to this image (tompero's main: 1.16 % → 2.89 %), so re-baseline `.quality-baseline.json` in the PR that bumps the image, and read a before/after across the bump as a step in the series, not a change in the code.
- **TypeScript complexity is parsed correctly.** The image ships lizard 1.26.1 (was 1.24.1). lizard 1.24.1 lost track of function boundaries after some TypeScript constructs (an arrow-function argument followed by an object argument, a `<` comparison inside a ternary, a template literal nested in another, JSX spread props) and counted every following function into the one where the parse went wrong, inflating it and hiding the rest. It also counted each `??` as two branches. TypeScript repos' complexity counts, `max` and hotspot scores shift with this image too; treat the bump as a step in the series. `tests/fixtures/ts-lizard-folds/` pins the fixed parse.

Since 0.8.0:

- **knip 6 reports are read.** knip 6's `--reporter json` has no top-level `files` list; an unused file is an `issues` row with its own non-empty `files` list. Earlier versions skipped such a report, so dead code read null. knip 5 reports count as before, and both give the same counts for the same code.
- **cargo-machete `ignored` entries count as suppressed dead code.** A crate listed under `[package.metadata.cargo-machete] ignored` or `[workspace.metadata.cargo-machete] ignored` in a non-excluded `Cargo.toml` drops out of `unused_dependencies`; it now adds one to `dead_code.by_kind.suppressed`, as a `#[allow(dead_code)]` does. **`suppressed` and `dead_code.total` rise** in Rust repos that already use these lists (replica-sync: +2), so re-baseline `.quality-baseline.json` in the PR that bumps the image, and read a before/after across the bump as a step in the series.

Since 0.8.1:

- **A report with no measured metric is never stored.** A run on an empty checkout (a failed clone) leaves `size`, `duplication`, `dead_code`, `complexity`, `cognitive`, `coverage` and `test_gap` all null; stored, it was a row of null metrics on the dashboard. `quality-report store` now refuses such a report with exit code 2 (`report … has no measured metric (empty checkout?); not stored`) before connecting, and `quality-collector collect` rejects such an artifact with a warning, like a fork's, without failing the run. Measured numbers do not change.

## Hotspots (`quality-collector hotspots`)

Run weekly by the homelab collector. For each repo in `QUALITY_HOTSPOT_REPOS` (comma-separated, owner `QUALITY_GITHUB_OWNER`) it makes a blob-less clone of the default branch with `GITHUB_TOKEN` (sent as an HTTP header, never in a URL or argument), then:

- **churn**: non-merge commits touching the file in the last 90 days. Bot and release-automation authors are dropped; author names and e-mails are never stored or printed.
- **fix_commits**: those commits whose subject is a Conventional Commits `fix`. Null for the whole repo when under half of its commits in the window follow Conventional Commits.
- **complexity** and **nloc**: lizard's cyclomatic complexity and NLOC summed over the file's functions, with the same excludes as the report (defaults plus the repo's `.quality.yml`). Test code is left out by the test gap's rules (test files, Rust integration tests and `#[cfg(test)]` code): a fix usually adds a test, so test files would rank on the fixes themselves. Files lizard doesn't parse are skipped, so YAML- or HCL-only repos get no rows.
- **score** = (churn / max churn) × (complexity / max complexity), maxima over the parsed files; **rank** orders every file with churn.

Rows go to the `hotspots` table under the week's Monday (UTC), replacing that repo's rows for the week. A repo that can't be cloned or measured keeps its earlier weeks and makes the run exit 1. A lost database connection (a Postgres restart, say) is retried once on a fresh connection after 5 seconds; a second loss ends the run with `error: database error while storing <repo>: <class>`. A failure to connect at the start says `while connecting`.

## Mutation scores (`quality-report mutation`)

```bash
quality-report mutation [--tool auto|stryker|mutmut|cargo-mutants|gremlins] [--store] PATH...
```

Each `PATH` is a file or a directory. A file is read whatever its name. A directory is searched for the tools' result files by name: `mutation.json` (Stryker), `mutmut-cicd-stats.json` (mutmut), `outcomes.json` (cargo-mutants, `mutants.out/outcomes.json`) and `gremlins.json` (Gremlins); with `--tool X` only that tool's file name. Directories called `mutants.out.old` (cargo-mutants' previous run), `.stryker-tmp` (Stryker's sandbox copies), `node_modules` and `.git` are skipped, and other files are never read, so Stryker's `stryker-incremental.json` and cargo-mutants' `mutants.json` don't count twice. A `PATH` that doesn't exist warns `<path> not found`, so a package whose report is missing doesn't shrink the score unnoticed. With `--tool auto` (the default) the tool is recognised from each file's shape. Several result files (packages, crates) are summed before the score is taken; result files of more than one tool in one run are an error.

**Score** = (caught + timeout) / (caught + timeout + missed + no_coverage) × 100, rounded half up to one decimal. Each tool's statuses map to the five counts:

| Tool | caught | timeout | missed | no_coverage | excluded (not in the score) |
|---|---|---|---|---|---|
| Stryker | `Killed` | `Timeout` | `Survived` | `NoCoverage` | `Ignored`, `CompileError`, `RuntimeError` |
| mutmut | `killed`, `suspicious`, `segfault` | `timeout` | `survived` | `no_tests` | `skipped` |
| cargo-mutants | `CaughtMutant` | `Timeout` | `MissedMutant` | (none: 0) | `Unviable` |
| Gremlins | `KILLED` | `TIMED OUT` | `LIVED` | `NOT COVERED` | `NOT VIABLE`, `SKIPPED` |

- cargo-mutants' counts come from `outcomes[].summary`, leaving out the unmutated `Baseline` run.
- mutmut's `total` also counts mutants the stats file doesn't list by status (`not_checked`, `caught_by_type_check`); the difference counts as excluded, so `total` matches mutmut's.
- A status outside the table (a new tool version, Stryker's `Pending`) counts as excluded, with one warning per status in each file, so a tool upgrade neither breaks recording nor moves the score silently.
- Gremlins' own *efficacy* is KILLED / (KILLED + LIVED), leaving out both `TIMED OUT` and `NOT COVERED`, so the score here can differ from the efficacy a repo's Gremlins threshold checks.
- A run that scored nothing (no mutants, Gremlins' `files: null`, every mutant excluded) is unparseable, never a 0 % score.

**Output.** stdout is only the JSON summary: `schema` (1), `repo`, `commit`, `branch`, `ci_system`, `run_ref`, `ran_at` (the time of the CLI run, UTC), `tool`, the five counts, `total` (every mutant the tool reported, excluded ones included; a jump marks a change of scope), `score`, and `parts` (per result file: `path` and the five counts). Repo, commit, branch, CI system and run come from the CI's environment as for `quality-report run` (on Woodpecker `CI_REPO_NAME`, `CI_COMMIT_SHA`, `CI_COMMIT_SOURCE_BRANCH` or else `CI_COMMIT_BRANCH`, `CI_PIPELINE_NUMBER`), each overridable with its `QUALITY_*` variable (`QUALITY_RUN` for the run).

**Exit codes:** 2 when no result file is found (argparse also exits 2 on a usage error: an unknown `--tool`, no `PATH`), 1 when a result file is unparseable or unreadable, otherwise 0. `stored`, `already stored` and every warning go to stderr.

**`--store`** inserts the summary into `mutation_runs` with `QUALITY_DB_URL` (the writer role), keyed by `(repo, ci_system, run_ref)`; a second insert of the same run adds nothing. Every store problem is a warning on stderr, `mutation score not stored: <reason>`, and the exit code stays 0: no `QUALITY_DB_URL`, no run reference, or a database error (named by its class and SQLSTATE, never the URL or the server's message). `raw` holds this JSON summary, never the tool's output: a Stryker `mutation.json` embeds the source and every mutant, and none of that is stored, printed or logged.

**Woodpecker.** After the mutation step of `.woodpecker/mutation.yaml`:

```yaml
  - name: mutation-score
    image: ghcr.io/jfms7s/quality-report:0.6.0@sha256:<digest>
    failure: ignore
    when:
      - status: [success, failure]
    commands:
      - quality-report mutation --store <the repo's report paths>
    backend_options:
      kubernetes:
        resources:
          requests: { cpu: 100m, memory: 128Mi }
          limits: { cpu: "1", memory: 512Mi }
        secrets:
          - { name: woodpecker-quality-secrets, key: QUALITY_DB_URL, target: { env: QUALITY_DB_URL } }
```

`status: [success, failure]` records the score even when the run fell under its threshold, and `failure: ignore` means a store or parse problem never turns the pipeline red. Pass the result files themselves (`mutants/mutmut-cicd-stats.json`, `reports/mutation/mutation.json`) rather than a whole working directory: mutmut's `mutants/` holds a mutated copy of the project, tests included, and any file in it named like a result file (a test fixture, say) would be read too. `mutants/` isn't skipped, since mutmut writes `mutmut-cicd-stats.json` there.

**GitHub (`quality-collector collect`).** For each repo in `QUALITY_MUTATION_REPOS` (comma-separated, owner `QUALITY_GITHUB_OWNER`; unset or empty skips this part) the nightly collect lists the `mutation-report` artifacts of the last 14 days (the artifacts' retention; quality reports keep their 3-day lookback) and:

- looks up the repo's default branch once per run;
- rejects, with a warning, an artifact from a fork, before looking at its branch, so a fork PR whose branch is called `main` is never stored;
- ignores, silently, artifacts from any other branch (the pull-request uploads, which recur every night);
- skips, without downloading, artifact ids already in `mutation_runs` for the repo (`ci_system` `github`);
- streams the zip to a temporary file, refusing more than 50 MiB, and reads only the result files (named as above, outside `mutants.out.old`, `.stryker-tmp`, `node_modules` and `.git`) from the zip in memory, each up to 32 MiB uncompressed and at most 64 per artifact. Nothing is extracted. The tool is the one the member's file name belongs to, not recognised from its shape.

`run_ref` is the artifact id and `ran_at` the artifact's creation time. A failure fails that artifact only, with a warning, and the run prints `<repo> mutation inserted=… skipped=… ignored=… rejected=… failed=…` per repo. A content failure (an unparseable result file, nothing scored, no result file, over a size cap) counts in `failed=` but never makes the run exit 1: the artifact is downloaded and fails the same way every night for 14 days, and an exit 1 each night would keep the CronJob's no-recent-success alert firing. Every other failure still makes the run exit 1: a transport or database failure (a download GitHub didn't serve, a row the database refused, a repo's stored ids that couldn't be read, GitHub refusing a repo) and any unforeseen error, which is a bug. Fork rejections never fail the run. (Quality-report artifacts are unchanged: any failed one makes the run exit 1.)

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
