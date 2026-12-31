#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Copy signed token-usage release assets from source repo to mirror repos.

Never rebuilds or recompresses archives and never holds signing keys.
Resolves each mirror's split commit matching ``hosts[host].tree_sha``, uploads
the byte-identical ``token-usage-release.json`` envelope (including its
cumulative ``key_transitions`` chain) and host ``.zip`` archive to a draft
release, verifies uploaded byte sizes and SHA-256 digests, and only then
publishes the draft release.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

SOURCE_REPO = "tytso/teds-kernel-skills"
RELEASE_TAG_PREFIX = "token-usage-"
ENVELOPE_FILENAME = "token-usage-release.json"
MAX_REDIRECT_HOPS = 5
MAX_JSON_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
ALLOWED_API_HOSTS = frozenset({"api.github.com"})
ALLOWED_UPLOAD_HOSTS = frozenset({"uploads.github.com"})
ALLOWED_ASSET_REDIRECT_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

MIRROR_REPOS: Dict[str, str] = {
    "agy": "tytso/agy-token-usage",
    "claude": "tytso/claude-token-usage",
    "codex": "tytso/codex-token-usage",
}


class MirrorReleaseError(RuntimeError):
    """Raised when mirroring signed release assets cannot complete safely."""


def _load_release_manifest() -> Any:
    scripts_dir = Path(__file__).resolve().parents[2] / "agy-plugins" / "token-usage" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import release_manifest  # noqa: E402

    return release_manifest


def _validate_https_origin(url: str, *, allowed_hosts: Optional[frozenset] = None) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise MirrorReleaseError(f"Refusing non-HTTPS URL: {parsed.scheme or '<relative>'}")
    if parsed.username is not None or parsed.password is not None:
        raise MirrorReleaseError("Refusing URL with embedded credentials")
    if parsed.port not in (None, 443):
        raise MirrorReleaseError("Refusing non-443 HTTPS port")
    host = (parsed.hostname or "").lower()
    if not host:
        raise MirrorReleaseError("Refusing URL without hostname")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise MirrorReleaseError(f"Refusing disallowed host {host!r}")
    return parsed


class _SafeMirrorRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS, host allowlist, hop cap, bounded body drain, and header stripping."""

    def __init__(self, *, allowed_hosts: Optional[frozenset] = None, max_hops: int = MAX_REDIRECT_HOPS):
        self._allowed_hosts = allowed_hosts
        self._max_hops = max_hops
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if fp is not None:
            try:
                fp.read(8192)
            except OSError:
                pass
            try:
                fp.close()
            except OSError:
                pass
        self._hops += 1
        if self._hops > self._max_hops:
            raise urllib.error.URLError(f"Too many redirects (>{self._max_hops})")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            old_parsed = urllib.parse.urlsplit(req.full_url)
            new_parsed = _validate_https_origin(resolved, allowed_hosts=self._allowed_hosts)
        except MirrorReleaseError as exc:
            raise urllib.error.URLError(str(exc)) from None
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is None:
            return None
        if (old_parsed.hostname or "").lower() != (new_parsed.hostname or "").lower():
            for hdr in ("Authorization", "Cookie", "Proxy-Authorization"):
                redirected.remove_header(hdr)
        return redirected


def _read_bounded(resp: Any, max_bytes: int, label: str) -> bytes:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise MirrorReleaseError(f"{label} exceeds maximum size of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


class ReleaseService(Protocol):
    """Abstract GitHub Releases/Commits API interface (real HTTP or test fake)."""

    def get_release_by_tag(self, repo: str, tag: str) -> Optional[Dict[str, Any]]: ...
    def list_releases(self, repo: str, *, per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]: ...
    def get_latest_release(self, repo: str) -> Optional[Dict[str, Any]]: ...
    def get_tag_commit_tree(self, repo: str, tag: str) -> Optional[str]: ...
    def get_commit_tree(self, repo: str, commitish: str) -> Optional[str]: ...
    def download_asset(self, url: str) -> bytes: ...
    def list_recent_commits(self, repo: str, branch: str = "main", per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]: ...
    def create_draft_release(self, repo: str, *, tag_name: str, target_commitish: str, name: str, body: str) -> Dict[str, Any]: ...
    def upload_asset(self, repo: str, release_id: Any, filename: str, data: bytes, content_type: str) -> Dict[str, Any]: ...
    def list_release_assets(self, repo: str, release_id: Any) -> List[Dict[str, Any]]: ...
    def publish_release(self, repo: str, release_id: Any, *, make_latest: str = "true") -> Dict[str, Any]: ...


class GitHubReleaseService:
    """GitHub REST API client using unredirected Authorization headers."""

    def __init__(self, token: str, api_base: str = "https://api.github.com", upload_base: str = "https://uploads.github.com"):
        if not token or not token.strip():
            raise MirrorReleaseError("MIRROR_TOKEN environment variable is required")
        self._token = token.strip()
        self._api_base = api_base.rstrip("/")
        self._upload_base = upload_base.rstrip("/")
        _validate_https_origin(self._api_base, allowed_hosts=ALLOWED_API_HOSTS)
        _validate_https_origin(self._upload_base, allowed_hosts=ALLOWED_UPLOAD_HOSTS)

    def _make_request(
        self,
        method: str,
        url: str,
        *,
        data: Optional[bytes] = None,
        accept: str = "application/vnd.github+json",
        content_type: Optional[str] = None,
        allowed_hosts: Optional[frozenset] = None,
    ) -> urllib.request.Request:
        _validate_https_origin(url, allowed_hosts=allowed_hosts)
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "token-usage-mirror-release",
        }
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        req.add_unredirected_header("Authorization", f"Bearer {self._token}")
        return req

    def _open(self, req: urllib.request.Request, *, timeout: int, allowed_hosts: Optional[frozenset]) -> Any:
        opener = urllib.request.build_opener(_SafeMirrorRedirectHandler(allowed_hosts=allowed_hosts))
        return opener.open(req, timeout=timeout)  # noqa: S310

    def _request_json(self, method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = self._make_request(
            method,
            url,
            data=data,
            content_type="application/json" if data is not None else None,
            allowed_hosts=ALLOWED_API_HOSTS,
        )
        with self._open(req, timeout=30, allowed_hosts=ALLOWED_API_HOSTS) as resp:
            raw = _read_bounded(resp, MAX_JSON_BYTES, "GitHub API JSON response")
        return json.loads(raw.decode("utf-8"))

    def get_release_by_tag(self, repo: str, tag: str) -> Optional[Dict[str, Any]]:
        url = f"{self._api_base}/repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        try:
            return self._request_json("GET", url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MirrorReleaseError(f"GET {url} failed ({exc.code}): {exc.reason}") from None

    def list_releases(self, repo: str, *, per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self._api_base}/repos/{repo}/releases?per_page={per_page}&page={page}"
        res = self._request_json("GET", url)
        return res if isinstance(res, list) else []

    def get_latest_release(self, repo: str) -> Optional[Dict[str, Any]]:
        url = f"{self._api_base}/repos/{repo}/releases/latest"
        try:
            return self._request_json("GET", url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MirrorReleaseError(f"GET {url} failed ({exc.code}): {exc.reason}") from None

    def get_commit_tree(self, repo: str, commitish: str) -> Optional[str]:
        url = f"{self._api_base}/repos/{repo}/git/commits/{urllib.parse.quote(commitish, safe='')}"
        try:
            commit_obj = self._request_json("GET", url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MirrorReleaseError(f"GET {url} failed ({exc.code}): {exc.reason}") from None
        tree = commit_obj.get("tree") or {}
        return tree.get("sha") if isinstance(tree.get("sha"), str) else None

    def get_tag_commit_tree(self, repo: str, tag: str) -> Optional[str]:
        ref_url = f"{self._api_base}/repos/{repo}/git/ref/tags/{urllib.parse.quote(tag, safe='')}"
        try:
            ref_obj = self._request_json("GET", ref_url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise MirrorReleaseError(f"GET {ref_url} failed ({exc.code}): {exc.reason}") from None
        obj = ref_obj.get("object") or {}
        sha = obj.get("sha")
        obj_type = obj.get("type")
        if obj_type == "tag" and isinstance(sha, str):
            tag_obj = self._request_json("GET", f"{self._api_base}/repos/{repo}/git/tags/{sha}")
            inner = tag_obj.get("object") or {}
            sha = inner.get("sha")
        if not isinstance(sha, str):
            return None
        return self.get_commit_tree(repo, sha)

    def download_asset(self, url: str) -> bytes:
        req = self._make_request(
            "GET",
            url,
            accept="application/octet-stream",
            allowed_hosts=ALLOWED_ASSET_REDIRECT_HOSTS,
        )
        with self._open(req, timeout=60, allowed_hosts=ALLOWED_ASSET_REDIRECT_HOSTS) as resp:
            return _read_bounded(resp, MAX_ARCHIVE_BYTES + 1, "Downloaded release asset")

    def list_recent_commits(self, repo: str, branch: str = "main", per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        url = (
            f"{self._api_base}/repos/{repo}/commits"
            f"?sha={urllib.parse.quote(branch, safe='')}&per_page={per_page}&page={page}"
        )
        res = self._request_json("GET", url)
        return res if isinstance(res, list) else []

    def create_draft_release(self, repo: str, *, tag_name: str, target_commitish: str, name: str, body: str) -> Dict[str, Any]:
        url = f"{self._api_base}/repos/{repo}/releases"
        return self._request_json(
            "POST",
            url,
            {
                "tag_name": tag_name,
                "target_commitish": target_commitish,
                "name": name,
                "body": body,
                "draft": True,
                "prerelease": False,
            },
        )

    def upload_asset(self, repo: str, release_id: Any, filename: str, data: bytes, content_type: str) -> Dict[str, Any]:
        url = f"{self._upload_base}/repos/{repo}/releases/{release_id}/assets?name={urllib.parse.quote(filename, safe='')}"
        req = self._make_request(
            "POST",
            url,
            data=data,
            content_type=content_type,
            allowed_hosts=ALLOWED_UPLOAD_HOSTS,
        )
        with self._open(req, timeout=120, allowed_hosts=ALLOWED_UPLOAD_HOSTS) as resp:
            raw = _read_bounded(resp, MAX_JSON_BYTES, "GitHub upload asset response")
        return json.loads(raw.decode("utf-8"))

    def list_release_assets(self, repo: str, release_id: Any) -> List[Dict[str, Any]]:
        url = f"{self._api_base}/repos/{repo}/releases/{release_id}/assets"
        res = self._request_json("GET", url)
        return res if isinstance(res, list) else []

    def publish_release(self, repo: str, release_id: Any, *, make_latest: str = "true") -> Dict[str, Any]:
        url = f"{self._api_base}/repos/{repo}/releases/{release_id}"
        return self._request_json("PATCH", url, {"draft": False, "make_latest": make_latest})


def resolve_mirror_commit_for_tree(
    service: ReleaseService,
    mirror_repo: str,
    expected_tree_sha: str,
    *,
    max_attempts: int = 24,
    max_pages: int = 5,
    sleep_seconds: float = 5.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> str:
    """Wait for and return the mirror commit SHA whose root Git tree equals expected_tree_sha."""
    for attempt in range(1, max_attempts + 1):
        for page in range(1, max_pages + 1):
            try:
                commits = service.list_recent_commits(mirror_repo, branch="main", per_page=100, page=page)
            except TypeError:
                # Backward compatibility with custom fakes accepting only (repo, branch, per_page).
                commits = service.list_recent_commits(mirror_repo, branch="main", per_page=100)
                if page > 1:
                    break
            for commit in commits:
                tree = (commit.get("commit") or {}).get("tree") or {}
                if tree.get("sha") == expected_tree_sha and isinstance(commit.get("sha"), str):
                    return commit["sha"]
            if len(commits) < 100:
                break
        if attempt < max_attempts:
            sleeper(sleep_seconds)
    raise MirrorReleaseError(
        f"Mirror {mirror_repo} has no commit on main matching tree_sha {expected_tree_sha} "
        f"after {max_attempts} attempts"
    )


def _find_draft_by_tag(
    service: ReleaseService,
    mirror_repo: str,
    tag_name: str,
    *,
    max_pages: int = 10,
) -> Optional[Dict[str, Any]]:
    """Locate a single draft release for tag_name via paginated releases listing.

    GitHub's ``GET /releases/tags/{tag}`` returns 404 for drafts, so draft
    resumption must enumerate ``GET /releases`` and refuse ambiguous matches.
    """
    if not hasattr(service, "list_releases"):
        return None
    matches: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        batch = service.list_releases(mirror_repo, per_page=100, page=page)
        for rel in batch:
            if isinstance(rel, dict) and rel.get("draft") and rel.get("tag_name") == tag_name:
                matches.append(rel)
        if len(batch) < 100:
            break
    if len(matches) > 1:
        ids = [m.get("id") for m in matches]
        raise MirrorReleaseError(
            f"Ambiguous draft releases on {mirror_repo} for {tag_name}: {ids}"
        )
    return matches[0] if matches else None


def _decide_make_latest(
    service: ReleaseService,
    rm: Any,
    *,
    host: str,
    mirror_repo: str,
    release_seq: int,
    manifest_sha256: str,
    root_keys: Any,
    approved_predecessor: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[str, Optional[Any]]:
    """Compute predecessor-bound make_latest decision.

    Returns ``(make_latest_str, incumbent_release_id)``. Fails visibly on
    transient errors, missing incumbent envelopes, equal-sequence digest
    conflicts, or unverified incumbents lacking an exact reviewed predecessor
    binding for this mirror and successor.
    """
    if not hasattr(service, "get_latest_release"):
        return "true", None
    latest = service.get_latest_release(mirror_repo)
    if latest is None:
        return "true", None
    latest_id = latest.get("id")
    latest_assets = latest.get("assets") or service.list_release_assets(mirror_repo, latest_id)
    latest_env = _find_asset(latest_assets, ENVELOPE_FILENAME)
    if latest_env is None:
        raise MirrorReleaseError(
            f"Incumbent latest release on {mirror_repo} (id={latest_id}) is missing {ENVELOPE_FILENAME}; "
            "refusing blind promotion."
        )
    latest_bytes = service.download_asset(_asset_download_url(latest_env))
    latest_env_sha = hashlib.sha256(latest_bytes).hexdigest()

    try:
        latest_ver = rm.verify_release_envelope(latest_bytes, host=host, trusted_keys=root_keys)
    except Exception as verify_exc:
        # Replacement-pin promotion requires an exact reviewed predecessor binding
        # for this mirror, incumbent envelope digest, and intended successor digest.
        binding = None
        if approved_predecessor:
            binding = approved_predecessor.get(host) or approved_predecessor.get(mirror_repo)
        if not isinstance(binding, Mapping):
            raise MirrorReleaseError(
                f"Incumbent latest release on {mirror_repo} failed verification ({verify_exc}) and no "
                "reviewed predecessor binding was supplied; refusing promotion."
            ) from None
        pred_seq = binding.get("predecessor_sequence")
        pred_sha = binding.get("predecessor_envelope_sha256")
        succ_sha = binding.get("successor_manifest_sha256")
        bind_repo = binding.get("repo") or mirror_repo
        if (
            bind_repo != mirror_repo
            or not isinstance(pred_seq, int)
            or pred_seq >= release_seq
            or pred_sha != latest_env_sha
            or succ_sha != manifest_sha256
        ):
            raise MirrorReleaseError(
                f"Reviewed predecessor binding for {mirror_repo} does not match incumbent envelope "
                f"({latest_env_sha[:12]}) or successor manifest ({manifest_sha256[:12]}); refusing promotion."
            ) from None
        return "true", latest_id

    if latest_ver.release_sequence > release_seq:
        return "false", latest_id
    if latest_ver.release_sequence == release_seq:
        if latest_ver.manifest_sha256 != manifest_sha256:
            raise MirrorReleaseError(
                f"Equal-sequence digest conflict on {mirror_repo} for sequence {release_seq}: "
                f"incumbent {latest_ver.manifest_sha256[:12]} vs candidate {manifest_sha256[:12]}"
            )
        return "true", latest_id
    return "true", latest_id


def _find_asset(assets: Sequence[Mapping[str, Any]], filename: str) -> Optional[Mapping[str, Any]]:
    for asset in assets:
        if asset.get("name") == filename:
            return asset
    return None


def _asset_download_url(asset: Mapping[str, Any]) -> str:
    url = asset.get("url") or asset.get("browser_download_url")
    if not isinstance(url, str) or not url:
        raise MirrorReleaseError(f"Asset {asset.get('name')!r} has no download URL")
    return url


def _verify_remote_assets(
    service: ReleaseService,
    assets: Sequence[Mapping[str, Any]],
    expected_files: Mapping[str, bytes],
) -> None:
    for filename, expected_bytes in expected_files.items():
        asset = _find_asset(assets, filename)
        if asset is None:
            raise MirrorReleaseError(f"Uploaded asset {filename!r} is missing from release")
        if asset.get("size") != len(expected_bytes):
            raise MirrorReleaseError(
                f"Uploaded asset {filename!r} size mismatch: expected {len(expected_bytes)}, got {asset.get('size')}"
            )
        downloaded = service.download_asset(_asset_download_url(asset))
        if hashlib.sha256(downloaded).hexdigest() != hashlib.sha256(expected_bytes).hexdigest():
            raise MirrorReleaseError(f"Uploaded asset {filename!r} SHA-256 mismatch")


def mirror_release(
    service: ReleaseService,
    source_tag: str,
    *,
    source_repo: str = SOURCE_REPO,
    mirror_repos: Mapping[str, str] = MIRROR_REPOS,
    max_tree_attempts: int = 24,
    sleep_seconds: float = 5.0,
    sleeper: Callable[[float], None] = time.sleep,
    trusted_keys: Optional[Any] = None,
    approved_predecessor: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Mirror one signed token-usage release from source_repo to all three mirrors."""
    if not source_tag.startswith(RELEASE_TAG_PREFIX):
        return {"skipped": True, "reason": f"Tag {source_tag!r} does not start with {RELEASE_TAG_PREFIX!r}"}

    src_release = service.get_release_by_tag(source_repo, source_tag)
    if src_release is None:
        raise MirrorReleaseError(f"Source release {source_repo}@{source_tag} not found")
    if src_release.get("draft") or src_release.get("prerelease"):
        return {
            "skipped": True,
            "reason": f"Source release {source_repo}@{source_tag} is a draft or prerelease",
        }
    src_assets = src_release.get("assets") or []

    env_asset = _find_asset(src_assets, ENVELOPE_FILENAME)
    if env_asset is None:
        raise MirrorReleaseError(f"Source release {source_repo}@{source_tag} is missing {ENVELOPE_FILENAME}")
    envelope_bytes = service.download_asset(_asset_download_url(env_asset))

    # Verify dual signatures with locally pinned keys before parsing or uploading anything.
    rm = _load_release_manifest()
    root_keys = trusted_keys if trusted_keys is not None else rm.production_trusted_keys()
    verified_by_host: Dict[str, Any] = {}
    for host in ("agy", "claude", "codex"):
        try:
            verified_by_host[host] = rm.verify_release_envelope(
                envelope_bytes, host=host, trusted_keys=root_keys
            )
        except Exception as exc:
            raise MirrorReleaseError(
                f"Source {ENVELOPE_FILENAME} failed dual-signature verification for {host}: {exc}"
            ) from None

    # Option 1: all three variants share one unified version and source tag is token-usage-v{version}.
    versions = {h: verified_by_host[h].host_entry.version for h in ("agy", "claude", "codex")}
    if len(set(versions.values())) != 1:
        raise MirrorReleaseError(f"Signed manifest versions disagree across hosts: {versions}")
    unified_version = versions["agy"]
    expected_source_tag = f"token-usage-v{unified_version}"
    if source_tag != expected_source_tag:
        raise MirrorReleaseError(
            f"Source tag {source_tag!r} does not match signed unified version ({expected_source_tag!r})"
        )
    release_seq = verified_by_host["agy"].release_sequence

    results: Dict[str, Any] = {}
    errors: Dict[str, str] = {}

    for host, mirror_repo in mirror_repos.items():
        try:
            entry = verified_by_host[host].host_entry
            version = entry.version
            tree_sha = entry.tree_sha
            zip_name = entry.archive_filename
            zip_size = entry.archive_size
            zip_sha = entry.archive_sha256

            zip_asset = _find_asset(src_assets, zip_name)
            if zip_asset is None:
                raise MirrorReleaseError(f"Source release is missing archive asset {zip_name!r}")
            zip_bytes = service.download_asset(_asset_download_url(zip_asset))
            if len(zip_bytes) != zip_size or hashlib.sha256(zip_bytes).hexdigest() != zip_sha:
                raise MirrorReleaseError(f"Source archive {zip_name!r} does not match manifest size/SHA-256")

            mirror_tag = f"v{version}"
            expected_files = {ENVELOPE_FILENAME: envelope_bytes, zip_name: zip_bytes}

            # Verify existing tag's actual commit tree if the tag already exists.
            existing_tree = (
                service.get_tag_commit_tree(mirror_repo, mirror_tag)
                if hasattr(service, "get_tag_commit_tree")
                else None
            )
            if existing_tree is not None and existing_tree != tree_sha:
                raise MirrorReleaseError(
                    f"Existing tag {mirror_repo}@{mirror_tag} points to tree {existing_tree}, "
                    f"expected {tree_sha}"
                )

            existing = service.get_release_by_tag(mirror_repo, mirror_tag)
            if existing is not None and not existing.get("draft"):
                existing_assets = existing.get("assets") or service.list_release_assets(mirror_repo, existing["id"])
                try:
                    _verify_remote_assets(service, existing_assets, expected_files)
                except MirrorReleaseError as exc:
                    raise MirrorReleaseError(
                        f"Conflicting existing release {mirror_repo}@{mirror_tag}: {exc}"
                    ) from None
                # Reconcile make_latest even on already_published reruns.
                make_latest, incumbent_id = _decide_make_latest(
                    service,
                    rm,
                    host=host,
                    mirror_repo=mirror_repo,
                    release_seq=release_seq,
                    manifest_sha256=verified_by_host[host].manifest_sha256,
                    root_keys=root_keys,
                    approved_predecessor=approved_predecessor,
                )
                if make_latest == "true" and incumbent_id != existing["id"]:
                    service.publish_release(mirror_repo, existing["id"], make_latest="true")
                    latest_after = service.get_latest_release(mirror_repo) if hasattr(service, "get_latest_release") else None
                    if latest_after is not None and latest_after.get("id") != existing["id"]:
                        raise MirrorReleaseError(
                            f"Post-reconciliation latest pointer on {mirror_repo} did not advance to {mirror_tag}"
                        )
                results[host] = {
                    "repo": mirror_repo,
                    "tag": mirror_tag,
                    "make_latest": make_latest,
                    "status": "already_published",
                }
                continue

            # Enumerate drafts via paginated releases list (get_release_by_tag returns 404 for drafts).
            draft_existing = (
                existing
                if (existing is not None and existing.get("draft"))
                else _find_draft_by_tag(service, mirror_repo, mirror_tag)
            )

            if draft_existing is not None:
                # Verify draft target_commitish resolves to tree_sha even when no tag exists yet.
                draft_target = draft_existing.get("target_commitish")
                if hasattr(service, "get_commit_tree") and isinstance(draft_target, str) and draft_target:
                    draft_tree = service.get_commit_tree(mirror_repo, draft_target)
                    if draft_tree is None or draft_tree != tree_sha:
                        raise MirrorReleaseError(
                            f"Existing draft {mirror_repo}@{mirror_tag} (id={draft_existing['id']}) "
                            f"targets tree {draft_tree!r}, expected {tree_sha!r}"
                        )
                release_id = draft_existing["id"]
                status_label = "resumed_draft"
            else:
                target_commitish = resolve_mirror_commit_for_tree(
                    service,
                    mirror_repo,
                    tree_sha,
                    max_attempts=max_tree_attempts,
                    sleep_seconds=sleep_seconds,
                    sleeper=sleeper,
                )
                draft = service.create_draft_release(
                    mirror_repo,
                    tag_name=mirror_tag,
                    target_commitish=target_commitish,
                    name=f"token-usage {version} (release {release_seq})",
                    body=f"Signed release {release_seq} mirrored from {source_repo}@{source_tag}.",
                )
                release_id = draft["id"]
                status_label = "published"

            # Upload only missing assets; reject conflicting pre-existing draft assets.
            current_assets = service.list_release_assets(mirror_repo, release_id)
            for fname, fbytes in expected_files.items():
                already = _find_asset(current_assets, fname)
                if already is not None:
                    _verify_remote_assets(service, [already], {fname: fbytes})
                    continue
                ctype = "application/json" if fname.endswith(".json") else "application/zip"
                service.upload_asset(mirror_repo, release_id, fname, fbytes, ctype)

            # Verify uploaded byte counts and digests BEFORE publishing the draft.
            uploaded_assets = service.list_release_assets(mirror_repo, release_id)
            _verify_remote_assets(service, uploaded_assets, expected_files)

            # Recheck predecessor-bound make_latest immediately before promotion.
            make_latest, _incumbent_id = _decide_make_latest(
                service,
                rm,
                host=host,
                mirror_repo=mirror_repo,
                release_seq=release_seq,
                manifest_sha256=verified_by_host[host].manifest_sha256,
                root_keys=root_keys,
                approved_predecessor=approved_predecessor,
            )

            service.publish_release(mirror_repo, release_id, make_latest=make_latest)

            # Read back the tag tree, assets, and latest pointer after publishing.
            if hasattr(service, "get_tag_commit_tree"):
                rb_tree = service.get_tag_commit_tree(mirror_repo, mirror_tag)
                if rb_tree is not None and rb_tree != tree_sha:
                    raise MirrorReleaseError(
                        f"Post-publish tag {mirror_repo}@{mirror_tag} resolved to tree {rb_tree}, expected {tree_sha}"
                    )
            rb_assets = service.list_release_assets(mirror_repo, release_id)
            _verify_remote_assets(service, rb_assets, expected_files)
            if make_latest == "true" and hasattr(service, "get_latest_release"):
                rb_latest = service.get_latest_release(mirror_repo)
                if rb_latest is not None and rb_latest.get("id") != release_id:
                    raise MirrorReleaseError(
                        f"Post-publish latest pointer on {mirror_repo} is id={rb_latest.get('id')}, "
                        f"expected id={release_id}"
                    )
            results[host] = {
                "repo": mirror_repo,
                "tag": mirror_tag,
                "make_latest": make_latest,
                "status": status_label,
            }
        except Exception as exc:
            errors[host] = str(exc)

    if errors:
        raise MirrorReleaseError(f"Mirror publication failed: {errors}")

    return {"skipped": False, "source_tag": source_tag, "release_sequence": release_seq, "mirrors": results}


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-repo", default=os.environ.get("GITHUB_REPOSITORY") or SOURCE_REPO)
    p.add_argument("--tag", required=True, help="Source release tag (e.g. token-usage-v1.7.0)")
    p.add_argument(
        "--approved-predecessor-file",
        default="",
        help="Optional JSON mapping host-> {repo, predecessor_sequence, predecessor_envelope_sha256, successor_manifest_sha256} for replacement-pin promotion",
    )
    args = p.parse_args(list(argv) if argv is not None else None)
    approved_pred = (
        json.loads(Path(args.approved_predecessor_file).read_text(encoding="utf-8"))
        if args.approved_predecessor_file
        else None
    )
    token = os.environ.get("MIRROR_TOKEN", "")
    service = GitHubReleaseService(token=token)
    out = mirror_release(
        service,
        args.tag,
        source_repo=args.source_repo,
        approved_predecessor=approved_pred,
    )
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
