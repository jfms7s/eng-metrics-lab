# quality-report action

Runs `quality-report` in its container image against the checked-out repo, uploads
`.quality/report.json` as an artifact and fails the job if the ratchet against
`.quality-baseline.json` is violated.

```yaml
jobs:
  quality:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
      - uses: jfms7s/eng-metrics-lab/action@v0.6.0  # or a full commit SHA
```

Pin the action to a release tag (`vX.Y.Z`) or a commit SHA. There is no moving `v0` git tag:
the release workflow no longer moves it, and the old `v0` tag stays at 0.6.0. The image the
action runs defaults to the exact version the action ships with, so pinning the action pins
the image too; pass `image:` to run another one.

| Input | Default |
| --- | --- |
| `image` | `ghcr.io/jfms7s/quality-report:0.8.1` |
| `artifact-name` | `quality-report` |
| `require-tight` | `auto` |

`require-tight` makes the ratchet step fail when any metric is better than the baseline, so
the baseline only ever moves down. `auto` does that on `pull_request` events only, `true`
always, `false` never. The failing step prints the new baseline JSON between
`BEGIN`/`END .quality-baseline.json` markers; commit it as `.quality-baseline.json` in the
same PR.

Besides the report artifact, the action uploads `.quality/details.json` (the offending
functions and clones) as `<artifact-name>-details`, and a final step (`if: always()`)
appends `quality-report feedback` to the job's step summary: headline numbers, the
ratchet result and the worst offenders. The feedback is advisory and never fails the job.
The action also passes the host workspace path into the container as
`QUALITY_HOST_WORKSPACE`, so coverage fragments written by host-side tests match repo files.
