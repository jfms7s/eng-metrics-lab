#!/usr/bin/env bash
# Full mutmut run over the packages [tool.mutmut] in pyproject.toml mutates, then the score check:
# run by .github/workflows/mutation.yml, which uploads reports/mutation/.
# Run locally from the repo root (installs '.[dev]', mutmut included, into .venv):
#   TMPDIR=$HOME/.cache/mutation-tmp bash scripts/ci/mutation.sh
# Arguments go to `mutmut run` as mutant-name globs, to run part of it: ... mutation.sh 'collector.github.*'
set -euo pipefail
cd "$(dirname "$0")/../.."
# Score = (killed + timeout + suspicious + segfault) / (those + survived + no_tests); skipped is left out.
THRESHOLD="${MUTATION_THRESHOLD:-77}"
# The test guard: the tests fake GitHub (responses), git clones (local paths) and Postgres, and the
# db tests are deselected. Still, no token or database URL reaches a mutant.
for name in $(compgen -e); do
  case "$name" in GITHUB_TOKEN | QUALITY_*) unset "$name" ;; esac
done

[ -x .venv/bin/python ] || uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e '.[dev]'
mkdir -p reports/mutation
# mutmut's progress line redraws with \r thousands of times: keep it out of the log and print its
# latest state once a minute, so a run cut off by the job timeout still shows how far it got.
progress() { tr '\r' '\n' < reports/mutation/mutmut-run.log | { grep -v '^[[:space:]]*$' || true; } | tail -n "$1"; }
rc=0
.venv/bin/mutmut run --max-children 2 "$@" > reports/mutation/mutmut-run.log 2>&1 &
pid=$!
while ! timeout 60 tail --pid="$pid" -f /dev/null; do echo "$(date -u +%H:%M:%S) $(progress 1)"; done
wait "$pid" || rc=$?
progress 3
[ "$rc" -eq 0 ] || { echo "mutmut run failed (exit $rc)"; exit "$rc"; }
.venv/bin/mutmut export-cicd-stats
cp mutants/mutmut-cicd-stats.json reports/mutation/
# Without the mutants a partial run (globs) left unchecked.
.venv/bin/mutmut results | { grep -v ': not checked$' || true; } > reports/mutation/mutmut-results.txt
echo "--- surviving / untested mutants (mutmut show <name> prints the diff) ---"
cat reports/mutation/mutmut-results.txt
echo "--- stats ---"
cat reports/mutation/mutmut-cicd-stats.json; echo
.venv/bin/python - "$THRESHOLD" reports/mutation/mutmut-cicd-stats.json <<'PY'
import json, math, sys
threshold = float(sys.argv[1])
s = json.load(open(sys.argv[2]))
caught = s["killed"] + s["timeout"] + s["suspicious"] + s["segfault"]
scored = caught + s["survived"] + s["no_tests"]
score = math.floor(caught / max(scored, 1) * 1000 + 0.5) / 10
print(f"mutation score {score} (threshold {threshold:g})")
sys.exit(0 if score >= threshold else 1)
PY
