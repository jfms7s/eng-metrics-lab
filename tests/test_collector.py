import io
import json
import struct
import threading
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests
import responses

import collector.github as cgithub
import collector.main as cmain
from collector.github import (
    BadReportError,
    CollectorError,
    download_report,
    list_report_artifacts,
    new_session,
)
from collector.main import collect, main

NOW = datetime.now(UTC)
OWNER, REPO = "jfms7s", "replica-sync"
LIST_URL = f"https://api.github.com/repos/{OWNER}/{REPO}/actions/artifacts"
OTHER_URL = f"https://api.github.com/repos/{OWNER}/other/actions/artifacts"
TOKEN = "ghp_supersecret_token_value"


def zip_bytes(
    report: dict | None = None, name: str = "report.json", raw: bytes | None = None
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, raw if raw is not None else json.dumps(report))
    return buf.getvalue()


def artifact(
    id_,
    age_days=0.0,
    expired=False,
    branch="main",
    sha=None,
    repo_id=None,
    head_repo_id=None,
):
    run = {"head_branch": branch, "head_sha": sha or f"c{id_}"}
    if repo_id is not None:
        run["repository_id"] = repo_id
    if head_repo_id is not None:
        run["head_repository_id"] = head_repo_id
    return {
        "id": id_,
        "created_at": (NOW - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expired": expired,
        "workflow_run": run,
    }


def session():
    return new_session(TOKEN)


def since():
    return NOW - timedelta(days=3)


def add_zip(id_, body, url=LIST_URL):
    responses.add(responses.GET, f"{url}/{id_}/zip", body=body, status=200)


def add_other_repo(report):
    """A second repo, `other`, with one good artifact (2, commit c2) for main() to collect."""
    responses.add(responses.GET, OTHER_URL, json={"artifacts": [artifact(2, 0.1)]})
    add_zip(2, zip_bytes(report("c2", "other")), url=OTHER_URL)


@pytest.fixture
def report(sample):
    def make(commit, repo=REPO):
        return {**sample, "commit": commit, "repo": repo}

    return make


@pytest.fixture
def stored(monkeypatch):
    """Fake insert_report backed by a set keyed on (repo, commit, branch)."""
    keys: set[tuple] = set()

    def fake_insert(conn, rep):
        key = (rep["repo"], rep["commit"], rep["branch"])
        if key in keys:
            return False
        keys.add(key)
        return True

    monkeypatch.setattr(cmain, "insert_report", fake_insert)
    return keys


@pytest.fixture
def gh_mock(report):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.add(
            responses.GET,
            LIST_URL,
            json={
                "artifacts": [
                    artifact(3, 0.5),
                    artifact(2, 1, expired=True),
                    artifact(1, 10),
                ]
            },
        )
        r.add(responses.GET, f"{LIST_URL}/3/zip", body=zip_bytes(report("c3")))
        yield r


@responses.activate
def test_lists_only_recent_unexpired():
    responses.add(
        responses.GET,
        LIST_URL,
        json={
            "artifacts": [
                artifact(3, 0.5, branch="main", sha="deadbeef"),
                artifact(2, 1, expired=True),
                artifact(1, 10),
            ]
        },
    )
    arts = list_report_artifacts(session(), OWNER, REPO, since=since())
    assert [a.id for a in arts] == [3]
    assert (arts[0].head_branch, arts[0].head_sha) == ("main", "deadbeef")
    assert arts[0].created_at.tzinfo is not None
    req = responses.calls[0].request
    assert "name=quality-report" in req.url and "per_page=100" in req.url
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["X-GitHub-Api-Version"] == "2022-11-28"


@responses.activate
def test_list_paginates_until_short_page():
    first = [artifact(i, 0.1) for i in range(100, 200)]
    responses.add(responses.GET, LIST_URL, json={"artifacts": first})
    responses.add(responses.GET, LIST_URL, json={"artifacts": [artifact(7, 0.2)]})
    arts = list_report_artifacts(session(), OWNER, REPO, since=since())
    assert len(arts) == 101
    assert "page=2" in responses.calls[1].request.url


@responses.activate
def test_list_stops_when_page_entirely_older():
    responses.add(
        responses.GET,
        LIST_URL,
        json={"artifacts": [artifact(i, 20) for i in range(100)]},
    )
    assert list_report_artifacts(session(), OWNER, REPO, since=since()) == []
    assert len(responses.calls) == 1


@pytest.mark.usefixtures("gh_mock")
def test_download_extracts_report_json():
    assert download_report(session(), OWNER, REPO, 3)["schema"] == 1


@pytest.mark.parametrize(
    "body",
    [
        b"not a zip",
        zip_bytes(name="other.json", report={}),
        zip_bytes(raw=b"{broken"),
        zip_bytes(raw=b"[1, 2]"),
    ],
)
@responses.activate
def test_download_bad_artifact_raises_value_error(body):
    add_zip(9, body)
    with pytest.raises(ValueError):
        download_report(session(), OWNER, REPO, 9)


@pytest.mark.usefixtures("gh_mock")
def test_collect_overlapping_window_counts_skipped(stored):
    first = collect(None, session(), OWNER, [REPO], since())
    second = collect(None, session(), OWNER, [REPO], since())
    assert (first.inserted, second.inserted, second.skipped) == (1, 0, 1)


@pytest.mark.usefixtures("gh_mock")
def test_collect_prints_summary_line(stored, capsys):
    collect(None, session(), OWNER, [REPO], since())
    assert (
        capsys.readouterr().out.strip()
        == f"{REPO} inserted=1 skipped=0 rejected=0 failed=0"
    )


@responses.activate
def test_collect_continues_after_bad_zip(stored, report):
    responses.add(
        responses.GET,
        LIST_URL,
        json={"artifacts": [artifact(5, 0.1), artifact(4, 0.2)]},
    )
    add_zip(5, b"corrupt")
    add_zip(4, zip_bytes(report("c4")))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.failed) == (1, 1)


@responses.activate
def test_collect_counts_download_http_error_as_failed(stored):
    responses.add(responses.GET, LIST_URL, json={"artifacts": [artifact(5, 0.1)]})
    responses.add(responses.GET, f"{LIST_URL}/5/zip", status=500)
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.failed) == (0, 1)


@pytest.mark.parametrize("status", [401, 403, 404])
@responses.activate
def test_list_auth_errors_raise_collector_error(status):
    responses.add(responses.GET, LIST_URL, status=status)
    with pytest.raises(CollectorError, match=str(status)):
        collect(None, session(), OWNER, [REPO], NOW)


@responses.activate
def test_list_server_error_raises_collector_error():
    responses.add(responses.GET, LIST_URL, status=502)
    with pytest.raises(CollectorError, match="502"):
        list_report_artifacts(session(), OWNER, REPO, since())


@responses.activate
def test_list_network_error_raises_collector_error():
    responses.add(
        responses.GET, LIST_URL, body=requests.ConnectionError(f"boom {TOKEN}")
    )
    with pytest.raises(CollectorError) as info:
        list_report_artifacts(session(), OWNER, REPO, since())
    assert TOKEN not in str(info.value)


# --- main ---

ENV = {
    "QUALITY_COLLECTOR_URL": "postgresql://u:dbpass@h/quality",
    "GITHUB_TOKEN": TOKEN,
    "QUALITY_GITHUB_OWNER": OWNER,
    "QUALITY_GITHUB_REPOS": f" {REPO} , ,other ",
}


class FakeConn:
    rollbacks = 0

    def rollback(self):
        self.rollbacks += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def main_env(monkeypatch, stored):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cmain, "connect", lambda url: FakeConn())


@pytest.mark.usefixtures("main_env")
@pytest.mark.parametrize("missing", list(ENV))
def test_collect_missing_env_exits_2(monkeypatch, capsys, missing):
    monkeypatch.delenv(missing)
    assert main(["collect"]) == 2
    assert missing in capsys.readouterr().err


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_collect_success_trims_repos(report, capsys):
    for repo, sha in ((REPO, "c1"), ("other", "c2")):
        url = f"https://api.github.com/repos/{OWNER}/{repo}/actions/artifacts"
        responses.add(
            responses.GET, url, json={"artifacts": [artifact(1, 0.1, sha=sha)]}
        )
        responses.add(responses.GET, f"{url}/1/zip", body=zip_bytes(report(sha, repo)))
    assert main(["collect"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        f"{REPO} inserted=1 skipped=0 rejected=0 failed=0",
        "other inserted=1 skipped=0 rejected=0 failed=0",
    ]


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_collect_exits_1_on_failed_but_processes_other_repos(report, capsys):
    _one_artifact(artifact(1, 0.1), b"corrupt")
    add_other_repo(report)
    assert main(["collect"]) == 1
    assert "other inserted=1" in capsys.readouterr().out


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_collect_401_exits_1_and_never_leaks_token(report, capsys):
    responses.add(
        responses.GET, LIST_URL, status=401, json={"message": "Bad credentials"}
    )
    add_other_repo(report)
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert "401" in captured.err
    assert "other inserted=1" in captured.out
    assert TOKEN not in captured.out + captured.err
    assert "dbpass" not in captured.out + captured.err


def test_main_collect_db_error_is_secret_safe(monkeypatch, capsys):
    import psycopg

    for k, v in ENV.items():
        monkeypatch.setenv(k, v)

    def boom(url):
        raise psycopg.OperationalError(f"could not connect {url}")

    monkeypatch.setattr(cmain, "connect", boom)
    assert main(["collect"]) == 1
    err = capsys.readouterr().err
    assert "OperationalError" in err and "dbpass" not in err


MIGRATE_ENV = {
    "QUALITY_ADMIN_URL": "postgresql://admin:adminpw@h/quality",
    "QUALITY_WRITER_PASSWORD": "w",
    "QUALITY_COLLECTOR_PASSWORD": "c",
    "QUALITY_GRAFANA_PASSWORD": "g",
}


def test_main_migrate_success(monkeypatch, capsys):
    for k, v in MIGRATE_ENV.items():
        monkeypatch.setenv(k, v)
    calls = []
    monkeypatch.setattr(cmain, "migrate", lambda url, pw: calls.append((url, pw)))
    assert main(["migrate"]) == 0
    assert capsys.readouterr().out.strip() == "migrated"
    assert calls == [
        (
            MIGRATE_ENV["QUALITY_ADMIN_URL"],
            {"writer": "w", "collector": "c", "grafana": "g"},
        )
    ]


def test_main_migrate_missing_env_exits_2(monkeypatch, capsys):
    for k, v in MIGRATE_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("QUALITY_GRAFANA_PASSWORD")
    assert main(["migrate"]) == 2
    assert "QUALITY_GRAFANA_PASSWORD" in capsys.readouterr().err


def test_main_migrate_db_error_is_secret_safe(monkeypatch, capsys):
    import psycopg

    for k, v in MIGRATE_ENV.items():
        monkeypatch.setenv(k, v)

    def boom(url, pw):
        raise psycopg.OperationalError("password=adminpw")

    monkeypatch.setattr(cmain, "migrate", boom)
    assert main(["migrate"]) == 1
    err = capsys.readouterr().err
    assert "OperationalError" in err and "adminpw" not in err


@responses.activate
def test_db_rejected_report_is_failed_rolled_back_and_run_continues(
    monkeypatch, report, capsys
):
    import psycopg

    conn = FakeConn()
    seen = []

    def fake_insert(c, rep):
        seen.append(rep["commit"])
        if rep["commit"] == "bad":
            raise psycopg.errors.DataError("invalid input postgresql://u:dbpass@h/q")
        return True

    monkeypatch.setattr(cmain, "insert_report", fake_insert)
    monkeypatch.setattr(cmain, "connect", lambda url: conn)
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    url = LIST_URL
    responses.add(
        responses.GET,
        url,
        json={"artifacts": [artifact(1, 0.1, sha="bad"), artifact(2, 0.2, sha="good")]},
    )
    responses.add(responses.GET, f"{url}/1/zip", body=zip_bytes(report("bad")))
    responses.add(responses.GET, f"{url}/2/zip", body=zip_bytes(report("good")))
    other = OTHER_URL
    responses.add(
        responses.GET, other, json={"artifacts": [artifact(3, 0.1, sha="next")]}
    )
    responses.add(
        responses.GET, f"{other}/3/zip", body=zip_bytes(report("next", "other"))
    )

    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert f"{REPO} inserted=1 skipped=0 rejected=0 failed=1" in captured.out
    assert "other inserted=1 skipped=0 rejected=0 failed=0" in captured.out
    assert conn.rollbacks == 1
    assert seen == ["bad", "good", "next"]
    assert "DataError" in captured.err and "dbpass" not in captured.out + captured.err


# --- untrusted artifact contents ---


def _one_artifact(art, body):
    responses.add(responses.GET, LIST_URL, json={"artifacts": [art]})
    add_zip(art["id"], body)


@responses.activate
def test_list_captures_repository_ids():
    responses.add(
        responses.GET,
        LIST_URL,
        json={
            "artifacts": [
                artifact(1, 0.1, repo_id=10, head_repo_id=10),
                artifact(2, 0.1),
            ]
        },
    )
    a, b = list_report_artifacts(session(), OWNER, REPO, since())
    assert (a.repository_id, a.head_repository_id, a.from_trusted_repo) == (
        10,
        10,
        True,
    )
    assert (b.repository_id, b.head_repository_id, b.from_trusted_repo) == (
        None,
        None,
        True,
    )


@pytest.mark.parametrize("repo_id,head_repo_id", [(10, 99), (10, None), (None, 10)])
@responses.activate
def test_fork_and_unverifiable_artifacts_are_rejected_without_download(
    stored, report, capsys, repo_id, head_repo_id
):
    responses.add(
        responses.GET,
        LIST_URL,
        json={
            "artifacts": [artifact(1, 0.1, repo_id=repo_id, head_repo_id=head_repo_id)]
        },
    )
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.rejected, s.failed) == (0, 1, 0)
    assert not stored
    assert len(responses.calls) == 1  # listing only, no zip fetched
    captured = capsys.readouterr()
    assert f"{REPO} inserted=0 skipped=0 rejected=1 failed=0" in captured.out
    assert "artifact 1 rejected" in captured.err and TOKEN not in captured.err


@responses.activate
def test_same_repo_artifact_is_collected(stored, report):
    _one_artifact(
        artifact(1, 0.1, repo_id=10, head_repo_id=10), zip_bytes(report("c1"))
    )
    assert collect(None, session(), OWNER, [REPO], since()).inserted == 1


@responses.activate
def test_report_naming_another_repo_is_rejected(stored, report, capsys):
    _one_artifact(artifact(1, 0.1), zip_bytes(report("c1", repo="victim")))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.rejected, s.failed) == (0, 1, 0)
    assert not stored
    assert "different repository" in capsys.readouterr().err


@responses.activate
def test_report_commit_differing_from_run_commit_is_rejected(stored, report, capsys):
    _one_artifact(artifact(1, 0.1, sha="realsha"), zip_bytes(report("forged")))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.rejected, s.failed) == (0, 1, 0)
    assert not stored
    assert "commit differs" in capsys.readouterr().err


@responses.activate
def test_report_with_no_measured_metric_is_rejected(stored, report, capsys):
    empty = {
        key: None
        for key in (
            "size",
            "duplication",
            "dead_code",
            "complexity",
            "cognitive",
            "coverage",
            "test_gap",
        )
    }
    _one_artifact(artifact(1, 0.1), zip_bytes(report("c1") | empty))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.rejected, s.failed) == (0, 1, 0)
    assert not stored
    assert "no measured metric" in capsys.readouterr().err


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_rejections_do_not_fail_the_run(report, capsys):
    responses.add(
        responses.GET,
        LIST_URL,
        json={"artifacts": [artifact(1, 0.1, repo_id=1, head_repo_id=2)]},
    )
    responses.add(responses.GET, OTHER_URL, json={"artifacts": []})
    assert main(["collect"]) == 0


@responses.activate
def test_download_over_cap_by_content_length_is_failed(monkeypatch, stored):
    monkeypatch.setattr("collector.github.MAX_DOWNLOAD_BYTES", 100)
    _one_artifact(artifact(1, 0.1), b"x" * 101)
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.failed, s.rejected) == (0, 1, 0)


def test_streamed_body_over_cap_is_refused_without_content_length(monkeypatch):
    from collector.github import BadReportError, _read_capped

    class Stub:
        headers: dict = {}  # noqa: RUF012

        @staticmethod
        def iter_content(_size):
            yield b"x" * 60
            yield b"x" * 60

    monkeypatch.setattr("collector.github.MAX_DOWNLOAD_BYTES", 100)
    with pytest.raises(BadReportError, match="size limit"):
        _read_capped(Stub)


@responses.activate
def test_report_json_over_cap_is_failed(monkeypatch, stored, report):
    monkeypatch.setattr("collector.github.MAX_REPORT_BYTES", 50)
    _one_artifact(artifact(1, 0.1), zip_bytes(report("c1")))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.failed) == (0, 1)
    assert not stored


@responses.activate
def test_report_just_under_cap_is_accepted(report):
    add_zip(1, zip_bytes(report("c1")))
    assert download_report(session(), OWNER, REPO, 1)["commit"] == "c1"


class _ArtifactServer:
    """Local HTTP server answering the artifact zip URL from a scripted status list."""

    def __init__(self, statuses, body):
        self.statuses = list(statuses)
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests += 1
                status = outer.statuses.pop(0) if outer.statuses else 200
                payload = body if status == 200 else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


def _plain_http_session():
    """A new_session whose retry adapter also serves http:// with no backoff delay."""
    s = session()
    adapter = s.get_adapter("https://")
    adapter.max_retries = adapter.max_retries.new(backoff_factor=0)
    s.mount("http://", adapter)
    return s


def test_session_retry_policy():
    retry = session().get_adapter("https://").max_retries
    assert retry.total == 3
    assert retry.connect == 3
    assert retry.read == 3
    assert retry.status == 3
    assert retry.backoff_factor == 1
    assert set(retry.status_forcelist) == {429, 500, 502, 503, 504}
    assert retry.allowed_methods == frozenset({"GET"})
    assert retry.respect_retry_after_header is True
    assert retry.raise_on_status is False


def test_download_retries_transient_server_error(monkeypatch, sample):
    with _ArtifactServer([503, 503, 200], zip_bytes(sample)) as server:
        monkeypatch.setattr(cgithub, "API", server.url)
        assert download_report(_plain_http_session(), OWNER, REPO, 7) == sample
        assert server.requests == 3


def test_download_does_not_retry_404(monkeypatch):
    with _ArtifactServer([404], b"") as server:
        monkeypatch.setattr(cgithub, "API", server.url)
        with pytest.raises(requests.HTTPError):
            download_report(_plain_http_session(), OWNER, REPO, 7)
        assert server.requests == 1


# --- unreadable archives ---

_LOCAL_HEADER = 30  # fixed part of a zip local file header


def _deflated_zip(report: dict) -> bytearray:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("report.json", json.dumps(report))
    return bytearray(buf.getvalue())


def _central_header(body: bytearray) -> int:
    return body.index(b"PK\x01\x02")


def _corrupt_deflate(report: dict) -> bytes:
    """A zip whose report.json deflate stream opens with the reserved block type (zlib.error)."""
    body = _deflated_zip(report)
    name_len, extra_len = struct.unpack_from("<HH", body, 26)
    body[_LOCAL_HEADER + name_len + extra_len] = 0x07  # BFINAL=1, BTYPE=11 (reserved)
    return bytes(body)


def _unsupported_method(report: dict) -> bytes:
    """A zip whose report.json claims compression method 99 (NotImplementedError)."""
    body = _deflated_zip(report)
    struct.pack_into("<H", body, 8, 99)
    struct.pack_into("<H", body, _central_header(body) + 10, 99)
    return bytes(body)


def _encrypted(report: dict) -> bytes:
    """A zip whose report.json is flagged as encrypted (RuntimeError without a password)."""
    body = _deflated_zip(report)
    body[6] |= 0x01
    body[_central_header(body) + 8] |= 0x01
    return bytes(body)


def _truncated(report: dict) -> bytes:
    body = _deflated_zip(report)
    return bytes(body[: len(body) // 2])


def test_corrupt_deflate_stream_fixture_raises_zlib_error(sample):
    with (
        zipfile.ZipFile(io.BytesIO(_corrupt_deflate(sample))) as archive,
        pytest.raises(zlib.error),
    ):
        archive.read("report.json")


@pytest.mark.parametrize(
    "make", [_corrupt_deflate, _unsupported_method, _encrypted, _truncated]
)
@responses.activate
def test_unreadable_archive_raises_bad_report_error(make, sample):
    add_zip(9, make(sample))
    with pytest.raises(BadReportError, match="artifact 9"):
        download_report(session(), OWNER, REPO, 9)


@responses.activate
def test_archive_ending_early_raises_bad_report_error(monkeypatch, sample):
    # zipfile raises EOFError when the archive ends inside an entry's data; its overlap
    # checks make that hard to build by hand, so the read is stubbed instead.
    def short_read(*_args, **_kwargs):
        raise EOFError

    monkeypatch.setattr(zipfile.ZipFile, "read", short_read)
    add_zip(9, zip_bytes(sample))
    with pytest.raises(BadReportError, match="artifact 9"):
        download_report(session(), OWNER, REPO, 9)


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_collect_continues_after_corrupt_deflate_artifact(report, capsys):
    _one_artifact(artifact(1, 0.1), _corrupt_deflate(report("c1")))
    add_other_repo(report)
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert f"{REPO} inserted=0 skipped=0 rejected=0 failed=1" in captured.out
    assert "other inserted=1 skipped=0 rejected=0 failed=0" in captured.out
    assert "artifact 1 failed (BadReportError: artifact 1 is not a readable zip" in (
        captured.err
    )


# --- one bad artifact must not end the run (review 2026-12-07, round 2) ---


def _compressed_zip(report: dict, method: int, corrupt: bool) -> bytes:
    """A zip whose report.json uses `method`; `corrupt` overwrites the compressed stream."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as z:
        z.writestr("report.json", json.dumps(report))
    body = bytearray(buf.getvalue())
    if corrupt:
        name_len, extra_len = struct.unpack_from("<HH", body, 26)
        start = _LOCAL_HEADER + name_len + extra_len
        size = struct.unpack_from("<I", body, 18)[0]
        body[start : start + size] = bytes(size)
    return bytes(body)


@pytest.mark.parametrize("corrupt", [False, True])
@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
@responses.activate
def test_report_not_stored_or_deflated_raises_bad_report_error(method, corrupt, sample):
    add_zip(9, _compressed_zip(sample, method, corrupt))
    with pytest.raises(BadReportError, match="artifact 9"):
        download_report(session(), OWNER, REPO, 9)


@responses.activate
def test_stored_report_is_accepted(sample):
    add_zip(9, _compressed_zip(sample, zipfile.ZIP_STORED, corrupt=False))
    assert download_report(session(), OWNER, REPO, 9) == sample


@responses.activate
def test_deeply_nested_report_raises_bad_report_error():
    add_zip(9, zip_bytes(raw=b"[" * 200_000))
    with pytest.raises(BadReportError, match="not valid JSON"):
        download_report(session(), OWNER, REPO, 9)


@pytest.mark.parametrize(
    "section",
    [
        "ci",
        "size",
        "duplication",
        "dead_code",
        "complexity",
        "cognitive",
        "coverage",
        "test_gap",
        "ratchet",
    ],
)
@pytest.mark.parametrize("value", [[1], "x", 3, []])
@responses.activate
def test_report_with_non_object_section_raises_bad_report_error(section, value, sample):
    add_zip(9, zip_bytes({**sample, section: value}))
    with pytest.raises(BadReportError, match=f"{section} is not a JSON object"):
        download_report(session(), OWNER, REPO, 9)


@responses.activate
def test_report_with_null_section_is_accepted(sample):
    add_zip(9, zip_bytes({**sample, "cognitive": None}))
    assert download_report(session(), OWNER, REPO, 9)["cognitive"] is None


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_main_collect_counts_non_object_section_as_failed(report, capsys):
    _one_artifact(artifact(1, 0.1), zip_bytes({**report("c1"), "duplication": [1]}))
    add_other_repo(report)
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert f"{REPO} inserted=0 skipped=0 rejected=0 failed=1" in captured.out
    assert "other inserted=1 skipped=0 rejected=0 failed=0" in captured.out
    assert "(BadReportError: report.json duplication is not a JSON object)" in (
        captured.err
    )


class _Unforeseen(Exception):
    pass


@pytest.mark.usefixtures("main_env")
@responses.activate
def test_unforeseen_error_in_one_artifact_does_not_end_the_run(
    monkeypatch, report, capsys
):
    seen = []

    def flaky_insert(conn, rep):
        seen.append(rep["commit"])
        if rep["commit"] == "c1":
            raise _Unforeseen("payload fragment")
        return True

    monkeypatch.setattr(cmain, "insert_report", flaky_insert)
    url = LIST_URL
    responses.add(
        responses.GET,
        url,
        json={"artifacts": [artifact(1, 0.1, sha="c1"), artifact(3, 0.2, sha="c3")]},
    )
    responses.add(responses.GET, f"{url}/1/zip", body=zip_bytes(report("c1")))
    responses.add(responses.GET, f"{url}/3/zip", body=zip_bytes(report("c3")))
    add_other_repo(report)
    assert main(["collect"]) == 1
    captured = capsys.readouterr()
    assert seen == ["c1", "c3", "c2"]
    assert f"{REPO} inserted=1 skipped=0 rejected=0 failed=1" in captured.out
    assert "other inserted=1 skipped=0 rejected=0 failed=0" in captured.out
    assert "artifact 1 failed (_Unforeseen)" in captured.err
    assert "payload fragment" not in captured.err


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit])
@responses.activate
def test_interrupts_still_end_the_run(monkeypatch, stored, report, exc):
    def interrupted(conn, rep):
        raise exc

    monkeypatch.setattr(cmain, "insert_report", interrupted)
    _one_artifact(artifact(1, 0.1), zip_bytes(report("c1")))
    with pytest.raises(exc):
        collect(None, session(), OWNER, [REPO], since())


# --- counts and limits ---


@responses.activate
def test_collect_counts_every_rejected_and_failed_artifact_and_goes_on(stored, report):
    responses.add(
        responses.GET,
        LIST_URL,
        json={
            "artifacts": [
                artifact(1, 0.1, repo_id=10, head_repo_id=99),
                artifact(2, 0.2, repo_id=10, head_repo_id=99),
                artifact(3, 0.3),
                artifact(4, 0.4),
                artifact(5, 0.5),
            ]
        },
    )
    responses.add(responses.GET, f"{LIST_URL}/3/zip", status=500)
    responses.add(responses.GET, f"{LIST_URL}/4/zip", status=500)
    add_zip(5, zip_bytes(report("c5")))
    s = collect(None, session(), OWNER, [REPO], since())
    assert (s.inserted, s.rejected, s.failed) == (1, 2, 2)
    assert [commit for _, commit, _ in stored] == ["c5"]


@responses.activate
def test_download_of_exactly_the_size_caps_is_accepted(monkeypatch, report):
    rep = report("c1")
    body = zip_bytes(rep)
    monkeypatch.setattr(cgithub, "MAX_DOWNLOAD_BYTES", len(body))
    monkeypatch.setattr(cgithub, "MAX_REPORT_BYTES", len(json.dumps(rep)))
    responses.add(
        responses.GET,
        f"{LIST_URL}/1/zip",
        body=body,
        headers={"Content-Length": str(len(body))},
    )
    assert download_report(session(), OWNER, REPO, 1) == rep


@responses.activate
def test_list_and_download_set_a_timeout_and_download_streams(report):
    responses.add(responses.GET, LIST_URL, json={"artifacts": []})
    add_zip(1, zip_bytes(report("c1")))
    list_report_artifacts(session(), OWNER, REPO, since())
    download_report(session(), OWNER, REPO, 1)
    listing, download = (call.request.req_kwargs for call in responses.calls)
    assert listing["timeout"] == cgithub.TIMEOUT
    assert download["timeout"] == cgithub.TIMEOUT
    assert download["stream"] is True


@responses.activate
def test_list_keeps_artifacts_created_exactly_at_since():
    edge = datetime(2026, 1, 1, tzinfo=UTC)
    page = [
        {**artifact(i), "created_at": edge.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for i in range(cgithub.PER_PAGE)
    ]
    responses.add(responses.GET, LIST_URL, json={"artifacts": page})
    responses.add(responses.GET, LIST_URL, json={"artifacts": []})
    arts = list_report_artifacts(session(), OWNER, REPO, since=edge)
    assert len(arts) == cgithub.PER_PAGE
    # A page that reaches `since` is not "entirely older": the next one is still read.
    assert len(responses.calls) == 2
