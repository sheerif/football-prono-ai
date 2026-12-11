"""Remote coordination leases shared by Streamlit and GitHub Actions.

SQLite download claims remain useful within one database, but Cloud and Actions
use separate local SQLite files. This module arbitrates exhaustive sync through
compare-and-swap updates on a dedicated coordination branch. Concurrent writes
to other lease files still advance that branch, so CAS conflicts are retried
after re-reading the target lease. Transient GitHub failures are retried briefly.
Coordination remains fail-closed when ownership cannot be verified.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import threading
import time
from urllib.parse import quote

from services import git_backup

DEFAULT_BRANCH = "sync-coordination"
LEASE_PATH_PREFIX = "sync-locks"
LEASE_SECONDS = 900
REQUEST_ATTEMPTS = 3
_branch_lock = threading.Lock()
_branch_ready: set[tuple[str, str]] = set()


class RemoteLeaseUnavailable(RuntimeError):
    """Remote coordination cannot be verified; exhaustive sync must not run."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _repo_token() -> tuple[str, str]:
    token = git_backup._backup_token()
    repository = git_backup._setting(
        "GITHUB_BACKUP_REPOSITORY", git_backup._DEFAULT_REPOSITORY
    )
    if not token:
        raise RemoteLeaseUnavailable(
            "Token GitHub absent : verrou distant de synchronisation indisponible."
        )
    if not repository or "/" not in repository:
        raise RemoteLeaseUnavailable("Repository GitHub de coordination invalide.")
    return repository, token


def _branch() -> str:
    return git_backup._setting(
        "GITHUB_SYNC_COORDINATION_BRANCH", DEFAULT_BRANCH
    )


def _is_http_error(exc: Exception, code: int) -> bool:
    return f"({code})" in str(exc)


def _request(method: str, endpoint: str, token: str, payload: dict | None = None):
    """Retry transient GitHub API failures; never retry authorization or CAS errors."""
    for attempt in range(REQUEST_ATTEMPTS):
        try:
            return git_backup._request(method, endpoint, token, payload)
        except RuntimeError as exc:
            retryable = any(
                _is_http_error(exc, code) for code in (429, 500, 502, 503, 504)
            )
            if not retryable or attempt == REQUEST_ATTEMPTS - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


def _ensure_branch(repository: str, branch: str, token: str) -> None:
    identity = (repository, branch)
    with _branch_lock:
        if identity in _branch_ready:
            return
        root = f"/repos/{repository}"
        try:
            _request(
                "GET", f"{root}/git/ref/heads/{quote(branch, safe='')}", token
            )
            _branch_ready.add(identity)
            return
        except RuntimeError as exc:
            if not _is_http_error(exc, 404):
                raise

        marker = b"Remote synchronization lease coordination branch.\\n"
        marker_blob = _request(
            "POST",
            f"{root}/git/blobs",
            token,
            {
                "content": base64.b64encode(marker).decode("ascii"),
                "encoding": "base64",
            },
        )
        coordination_tree = _request(
            "POST",
            f"{root}/git/trees",
            token,
            {
                "tree": [
                    {
                        "path": ".coordination-root",
                        "mode": "100644",
                        "type": "blob",
                        "sha": marker_blob["sha"],
                    }
                ]
            },
        )
        empty_commit = _request(
            "POST",
            f"{root}/git/commits",
            token,
            {
                "message": "Initialize remote sync coordination branch",
                "tree": coordination_tree["sha"],
                "parents": [],
            },
        )
        try:
            _request(
                "POST",
                f"{root}/git/refs",
                token,
                {"ref": f"refs/heads/{branch}", "sha": empty_commit["sha"]},
            )
        except RuntimeError as exc:
            if not _is_http_error(exc, 422):
                raise
            _request(
                "GET", f"{root}/git/ref/heads/{quote(branch, safe='')}", token
            )
        _branch_ready.add(identity)


def _path(resource_key: str) -> str:
    digest = hashlib.sha256(str(resource_key).encode("utf-8")).hexdigest()
    return f"{LEASE_PATH_PREFIX}/{digest}.json"


def _read_lock(repository: str, branch: str, path: str, token: str):
    root = f"/repos/{repository}"
    endpoint = f"{root}/contents/{quote(path, safe='/')}?ref={quote(branch, safe='')}"
    try:
        response = _request("GET", endpoint, token)
    except RuntimeError as exc:
        if _is_http_error(exc, 404):
            return None, None
        raise
    encoded = response.get("content") or ""
    try:
        raw = base64.b64decode(encoded).decode("utf-8")
        record = json.loads(raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RemoteLeaseUnavailable("Fichier de lease distant illisible.") from exc
    return record, response.get("sha")


def _write_lock(
    repository: str,
    branch: str,
    path: str,
    token: str,
    record: dict,
    sha: str | None,
) -> bool:
    root = f"/repos/{repository}"
    payload = {
        "message": "Update remote full-sync lease",
        "content": base64.b64encode(
            (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\\n").encode()
        ).decode("ascii"),
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    try:
        _request(
            "PUT", f"{root}/contents/{quote(path, safe='/')}", token, payload
        )
        return True
    except RuntimeError as exc:
        if _is_http_error(exc, 409) or _is_http_error(exc, 422):
            return False
        raise


def _lease_is_active(record: dict | None, now: datetime.datetime) -> bool:
    if not record:
        return False
    try:
        expiry = datetime.datetime.fromisoformat(str(record["lease_until"]))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=datetime.UTC)
        return expiry > now
    except (KeyError, TypeError, ValueError):
        return False


def claim(
    resource_key: str,
    owner: str,
    *,
    lease_seconds: int = LEASE_SECONDS,
) -> bool:
    """Acquire or take over an expired lease using bounded CAS retries."""
    repository, token = _repo_token()
    branch = _branch()
    _ensure_branch(repository, branch, token)
    path = _path(resource_key)
    for attempt in range(REQUEST_ATTEMPTS):
        now = _now()
        existing, sha = _read_lock(repository, branch, path, token)
        if existing and existing.get("owner") != str(owner):
            if _lease_is_active(existing, now):
                return False
        record = {
            "resource_key": str(resource_key),
            "owner": str(owner),
            "claimed_at": now.isoformat(),
            "lease_until": (
                now + datetime.timedelta(seconds=max(1, int(lease_seconds)))
            ).isoformat(),
            "updated_at": now.isoformat(),
        }
        if _write_lock(repository, branch, path, token, record, sha):
            return True
        if attempt < REQUEST_ATTEMPTS - 1:
            time.sleep(0.05 * (attempt + 1))
    return False


def renew(
    resource_key: str,
    owner: str,
    *,
    lease_seconds: int = LEASE_SECONDS,
) -> bool:
    """Renew only an unexpired lease still owned by the caller."""
    repository, token = _repo_token()
    branch = _branch()
    _ensure_branch(repository, branch, token)
    path = _path(resource_key)
    for attempt in range(REQUEST_ATTEMPTS):
        now = _now()
        existing, sha = _read_lock(repository, branch, path, token)
        if not existing or not sha or existing.get("owner") != str(owner):
            return False
        if not _lease_is_active(existing, now):
            return False
        record = dict(existing)
        record["lease_until"] = (
            now + datetime.timedelta(seconds=max(1, int(lease_seconds)))
        ).isoformat()
        record["updated_at"] = now.isoformat()
        if _write_lock(repository, branch, path, token, record, sha):
            return True
        if attempt < REQUEST_ATTEMPTS - 1:
            time.sleep(0.05 * (attempt + 1))
    return False


def release(resource_key: str, owner: str) -> bool:
    """Delete the lease only if the remote record still belongs to this owner."""
    repository, token = _repo_token()
    branch = _branch()
    _ensure_branch(repository, branch, token)
    path = _path(resource_key)
    root = f"/repos/{repository}"
    for attempt in range(REQUEST_ATTEMPTS):
        existing, sha = _read_lock(repository, branch, path, token)
        if not existing or not sha or existing.get("owner") != str(owner):
            return False
        payload = {
            "message": "Release remote full-sync lease",
            "sha": sha,
            "branch": branch,
        }
        try:
            _request(
                "DELETE", f"{root}/contents/{quote(path, safe='/')}", token, payload
            )
            return True
        except RuntimeError as exc:
            if not (_is_http_error(exc, 409) or _is_http_error(exc, 422)):
                raise
            if attempt < REQUEST_ATTEMPTS - 1:
                time.sleep(0.05 * (attempt + 1))
    return False
