"""Fetch quality-report and mutation-report artifacts from the GitHub Actions API."""

from __future__ import annotations

import io
import json
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import IO

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from quality_report.mutation import (
    MutationParseError,
    Part,
    parse_result,
    result_file_tool,
)
from quality_report.store import SECTIONS

API = "https://api.github.com"
TIMEOUT = 30
PER_PAGE = 100
REPORT_FILE = "report.json"
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
MAX_REPORT_BYTES = 2 * 1024 * 1024
MUTATION_ARTIFACT = "mutation-report"
MAX_MUTATION_DOWNLOAD_BYTES = 50 * 1024 * 1024
# Each result file, uncompressed, and the number of result files in one artifact (M3).
MAX_RESULT_BYTES = 32 * 1024 * 1024
MAX_RESULT_FILES = 64
_CHUNK = 64 * 1024
_AUTH_STATUSES = (401, 403, 404)
# What zipfile raises for an archive it cannot open or decompress.
_UNREADABLE_ZIP = (
    zipfile.BadZipFile,
    zlib.error,
    NotImplementedError,
    RuntimeError,
    EOFError,
)
# GitHub artifact zips use only these; other methods' decoders raise their own errors.
_SUPPORTED_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
RETRY = Retry(
    total=3,
    connect=3,
    read=3,
    status=3,
    backoff_factor=1,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET"}),
    respect_retry_after_header=True,
    raise_on_status=False,
)


class CollectorError(Exception):
    """GitHub refused or could not serve a listing; the whole repo is unusable."""


class BadReportError(ValueError):
    """An artifact did not contain a usable report.json."""


@dataclass(frozen=True)
class Artifact:
    id: int
    created_at: datetime
    expired: bool
    head_branch: str
    head_sha: str
    repository_id: int | None = None
    head_repository_id: int | None = None

    @property
    def from_trusted_repo(self) -> bool:
        """True if the producing run belongs to the repository itself, not a fork.

        A public repo's artifact list includes fork-PR runs, whose contents the fork's author
        controls. With neither id present (older payloads) the artifact is assumed first-party;
        with only one present it cannot be verified, so it is not trusted.
        """
        if self.repository_id is None and self.head_repository_id is None:
            return True
        return (
            self.repository_id is not None
            and self.repository_id == self.head_repository_id
        )


def new_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    )
    session.mount("https://", HTTPAdapter(max_retries=RETRY))
    return session


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _to_artifact(raw: dict) -> Artifact:
    run = raw.get("workflow_run") or {}
    return Artifact(
        id=raw["id"],
        created_at=_parse_time(raw["created_at"]),
        expired=bool(raw.get("expired")),
        head_branch=run.get("head_branch") or "",
        head_sha=run.get("head_sha") or "",
        repository_id=run.get("repository_id"),
        head_repository_id=run.get("head_repository_id"),
    )


def _api_get(
    session: requests.Session,
    owner: str,
    repo: str,
    path: str,
    action: str,
    params: dict | None = None,
) -> requests.Response:
    """GET a repository API path; a CollectorError (never the token or URL) if GitHub cannot serve it."""
    try:
        resp = session.get(
            f"{API}/repos/{owner}/{repo}{path}", params=params, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        raise CollectorError(
            f"{owner}/{repo}: {action} failed ({type(exc).__name__})"
        ) from None
    if resp.status_code in _AUTH_STATUSES:
        raise CollectorError(f"{owner}/{repo}: GitHub returned HTTP {resp.status_code}")
    if not resp.ok:
        raise CollectorError(
            f"{owner}/{repo}: {action} failed with HTTP {resp.status_code}"
        )
    return resp


def _fetch_page(
    session: requests.Session, owner: str, repo: str, name: str, page: int
) -> list[Artifact]:
    """One page of the artifact listing; a CollectorError if GitHub cannot serve it."""
    params = {"name": name, "per_page": PER_PAGE, "page": page}
    resp = _api_get(session, owner, repo, "/actions/artifacts", "listing", params)
    return [_to_artifact(raw) for raw in resp.json().get("artifacts", [])]


def default_branch(session: requests.Session, owner: str, repo: str) -> str:
    """The repository's default branch; a CollectorError if GitHub cannot say."""
    resp = _api_get(session, owner, repo, "", "repository lookup")
    try:
        data = resp.json()
    except ValueError:
        data = None
    branch = data.get("default_branch") if isinstance(data, dict) else None
    if not isinstance(branch, str) or not branch:
        raise CollectorError(f"{owner}/{repo}: repository has no default branch")
    return branch


def list_report_artifacts(
    session: requests.Session,
    owner: str,
    repo: str,
    since: datetime,
    name: str = "quality-report",
) -> list[Artifact]:
    """Unexpired artifacts called `name` created at or after `since`, newest first."""
    found: list[Artifact] = []
    page = 1
    while True:
        batch = _fetch_page(session, owner, repo, name, page)
        found.extend(a for a in batch if not a.expired and a.created_at >= since)
        # Newest first: once a whole page predates `since`, later pages can only be older.
        if len(batch) < PER_PAGE or all(a.created_at < since for a in batch):
            return found
        page += 1


def _stream_capped(resp: requests.Response, out: IO[bytes], limit: int) -> None:
    """Copy the response body to `out`, refusing anything over `limit` bytes (checked up front and while streaming)."""
    declared = resp.headers.get("Content-Length", "")
    if declared.isdigit() and int(declared) > limit:
        raise BadReportError("artifact download exceeds the size limit")
    written = 0
    for chunk in resp.iter_content(_CHUNK):
        written += len(chunk)
        if written > limit:
            raise BadReportError("artifact download exceeds the size limit")
        out.write(chunk)


def _read_capped(resp: requests.Response) -> bytes:
    """The response body, refusing anything over MAX_DOWNLOAD_BYTES."""
    body = io.BytesIO()
    _stream_capped(resp, body, MAX_DOWNLOAD_BYTES)
    return body.getvalue()


def download_report(
    session: requests.Session, owner: str, repo: str, artifact_id: int
) -> dict:
    """Download an artifact zip and return its parsed report.json."""
    resp = session.get(
        f"{API}/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip",
        timeout=TIMEOUT,
        stream=True,
    )
    try:
        resp.raise_for_status()
        content = _read_capped(resp)
    finally:
        resp.close()
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            info = archive.getinfo(REPORT_FILE)
            if info.compress_type not in _SUPPORTED_METHODS:
                raise BadReportError(
                    f"artifact {artifact_id} uses an unsupported compression method"
                )
            if info.file_size > MAX_REPORT_BYTES:
                raise BadReportError(f"{REPORT_FILE} exceeds the size limit")
            data = archive.read(REPORT_FILE)
    except _UNREADABLE_ZIP as exc:
        # Corrupt, truncated, encrypted or unsupported archive: name the artifact, not its content.
        raise BadReportError(
            f"artifact {artifact_id} is not a readable zip ({type(exc).__name__})"
        ) from None
    except KeyError:
        raise BadReportError(f"artifact has no {REPORT_FILE}") from None
    try:
        report = json.loads(data)
    except (ValueError, RecursionError):
        # RecursionError: nesting deeper than the decoder's stack allows.
        raise BadReportError(f"{REPORT_FILE} is not valid JSON") from None
    if not isinstance(report, dict):
        raise BadReportError(f"{REPORT_FILE} is not a JSON object")
    for section in SECTIONS:
        if not isinstance(report.get(section), dict | None):
            raise BadReportError(f"{REPORT_FILE} {section} is not a JSON object")
    return report


def _result_members(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
    """(member, tool) for each result file (M2); other members are never read."""
    members = []
    for info in archive.infolist():
        tool = None if info.is_dir() else result_file_tool(PurePosixPath(info.filename))
        if tool is not None:
            members.append((info, tool))
    if len(members) > MAX_RESULT_FILES:
        raise BadReportError(f"artifact has more than {MAX_RESULT_FILES} result files")
    return members


def _shown(name: str) -> str:
    """A member name for a message: repr() so a newline can't forge a log line, cut to 80."""
    return repr(name)[:80]


def _read_part(archive: zipfile.ZipFile, info: zipfile.ZipInfo, tool: str) -> Part:
    """Parse one result file in memory; errors name the member, never its content."""
    name = _shown(info.filename)
    if info.compress_type not in _SUPPORTED_METHODS:
        raise BadReportError(f"{name} uses an unsupported compression method")
    if info.file_size > MAX_RESULT_BYTES:
        raise BadReportError(f"{name} exceeds the size limit")
    try:
        data = json.loads(archive.read(info))
    except (ValueError, RecursionError):
        raise BadReportError(f"{name} is not valid JSON") from None
    try:
        tool, counts = parse_result(data, tool)
    except MutationParseError as exc:
        raise MutationParseError(f"{name}: {exc}") from None
    return Part(info.filename, tool, counts)


def _read_mutation_zip(file: IO[bytes], artifact_id: int) -> list[Part]:
    try:
        with zipfile.ZipFile(file) as archive:
            parts = [
                _read_part(archive, info, tool)
                for info, tool in _result_members(archive)
            ]
    except _UNREADABLE_ZIP as exc:
        raise BadReportError(
            f"artifact {artifact_id} is not a readable zip ({type(exc).__name__})"
        ) from None
    if not parts:
        raise BadReportError(f"artifact {artifact_id} has no mutation result file")
    return parts


def download_mutation_parts(
    session: requests.Session, owner: str, repo: str, artifact_id: int
) -> list[Part]:
    """Download a mutation-report zip to a temporary file and parse its result files.

    Nothing is extracted: each result file is read from the zip in memory (M2), so member
    paths never touch the disk.
    """
    resp = session.get(
        f"{API}/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip",
        timeout=TIMEOUT,
        stream=True,
    )
    with tempfile.TemporaryFile() as tmp:
        try:
            resp.raise_for_status()
            _stream_capped(resp, tmp, MAX_MUTATION_DOWNLOAD_BYTES)
        finally:
            resp.close()
        tmp.seek(0)
        return _read_mutation_zip(tmp, artifact_id)
