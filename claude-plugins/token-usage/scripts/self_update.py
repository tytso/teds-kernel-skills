#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Check GitHub for a newer token-usage plugin release and update in place.

This module is shared, byte-for-byte, by the Antigravity (agy), Claude Code
and Codex variants of the plugin.  Each MCP server passes its ``host`` name;
everything host-specific lives in ``HOSTS`` below.

Two entry points are used by the MCP servers:

* :func:`check_for_update` fetches the dual-signed ``token-usage-release.json``
  envelope from the host's GitHub Releases mirror, verifies both Ed25519 and
  ML-DSA-65 signatures (plus any cumulative key-transition chain) against the
  locally pinned production keys, records monotonic trust state, and compares
  the signed version with the installed one.
* :func:`start_update` launches a detached helper process (staged into a
  private workspace and run with ``python -I -B``) that verifies the release
  and deterministic ``.zip`` archive digest locally before activating the
  verified files offline via the host's own plugin CLI.

The helper is detached because, for agy, updating means uninstalling the
plugin directory the MCP server is running from; the host may also restart
the MCP server part-way through.

How each host is updated:

* agy validates the verified staged directory with
  ``agy plugin validate --strict``, backs up the installed copy, uninstalls,
  and reinstalls locally; a failed install restores the backup.
* Claude Code stages the verified files into a versioned subdirectory of a
  private per-profile ``teds-token-usage`` local marketplace, transitions from
  any remote marketplace using ``--keep-data`` so ``CLAUDE_PLUGIN_DATA``
  survives, and activates offline.
* Codex stages the verified files into a private per-profile
  ``teds-token-usage`` local marketplace and installs into Codex's cache
  offline.

Updating is refused unless the running copy is the one the host installed
(see :func:`managed_install`): updating a development checkout would replace
the published copy or delete the user's work.

Zero dependencies: standard library only (Python 3.9+).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import errno
import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

try:
    import grp
    import pwd
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

PLUGIN_NAME = "token-usage"
DEFAULT_REF = "main"
# A version check reaches GitHub at most once a day per MCP server process.
# The cache lives in memory, so each harness start checks afresh, and the
# panel's Check button (force=True) bypasses it.
CHECK_CACHE_TTL_SECONDS = 24 * 60 * 60
REMINDER_DISMISS_TTL_SECONDS = 24 * 60 * 60
MANAGED_CACHE_TTL_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 15
CHECK_HTTP_TIMEOUT_SECONDS = 6
ARCHIVE_HTTP_TIMEOUT_SECONDS = 300
ARCHIVE_PER_SOCKET_TIMEOUT_SECONDS = 15
COMPARE_TIMEOUT_SECONDS = 6
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
# Limits on the unpacked archive, so a small download cannot fill the disk.
MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
MAX_EXTRACTED_FILES = 1000
MAX_REDIRECT_HOPS = 5
MAX_LOG_BYTES = 1024 * 1024
COMMAND_TIMEOUT_SECONDS = 300
STALE_RUNNING_SECONDS = 30 * 60
STARTUP_GRACE_SECONDS = 60

_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_REF_RE = re.compile(r"[A-Za-z0-9._/-]{1,128}")

HOSTS: Dict[str, Dict[str, Any]] = {
    "agy": {
        "display": "Antigravity",
        "repo": "tytso/agy-token-usage",
        "manifest": "plugin.json",
        "cli": "agy",
        "cli_env": ("AGY_BIN",),
        "data_env": ("PLUGIN_DATA",),
        "data_subdir": (".gemini", "config", "token-usage-update"),
        "restart_hint": "Restart token-usage_token-usage-mcp (or Antigravity) when it finishes.",
    },
    "claude": {
        "display": "Claude Code",
        "repo": "tytso/claude-token-usage",
        "manifest": ".claude-plugin/plugin.json",
        "cli": "claude",
        "cli_env": ("TOKEN_USAGE_CLAUDE_BIN", "CLAUDE_BIN", "CLAUDE_CODE_EXECPATH"),
        "marketplace": "teds-token-usage",
        "data_env": ("CLAUDE_PLUGIN_DATA",),
        "data_subdir": (".claude", "plugins", "data", "token-usage-teds-token-usage", "update"),
        "restart_hint": "Restart Claude Code when it finishes.",
    },
    "codex": {
        "display": "Codex",
        "repo": "tytso/codex-token-usage",
        "manifest": ".codex-plugin/plugin.json",
        "cli": "codex",
        "cli_env": ("TOKEN_USAGE_CODEX_BIN", "CODEX_BIN"),
        "marketplace": "teds-token-usage",
        "data_env": ("TOKEN_USAGE_PLUGIN_DATA", "PLUGIN_DATA"),
        "data_subdir": (".codex", "plugins", "data", "token-usage", "update"),
        "restart_hint": "Start a new Codex session when it finishes.",
    },
}

_check_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_managed_cache: Dict[str, Tuple[float, Tuple[bool, str, Dict[str, Any]]]] = {}
_reminder_dismissed_until: Dict[str, Tuple[float, float]] = {}
_FG_SLOT_LOCK = threading.Lock()
_fg_slot_busy = False

Fetcher = Callable[[str, int], bytes]
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _run_in_foreground_slot(
    fn: Callable[[], Any],
    timeout: float,
) -> Tuple[str, Any, Optional[BaseException]]:
    """Run one foreground check fetch in a single bounded daemon slot.

    Returns ``(status, value, error)`` where status is ``"ok"``, ``"error"``,
    ``"timeout"``, or ``"busy"``. Never spawns unbounded threads if a prior
    timed-out DNS or socket call is still draining.
    """
    global _fg_slot_busy
    with _FG_SLOT_LOCK:
        if _fg_slot_busy:
            return "busy", None, None
        _fg_slot_busy = True

    done = threading.Event()
    box: Dict[str, Any] = {}

    def _runner() -> None:
        global _fg_slot_busy
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc
        finally:
            with _FG_SLOT_LOCK:
                _fg_slot_busy = False
            done.set()

    t = threading.Thread(target=_runner, name="token-usage-check-slot", daemon=True)
    t.start()
    if not done.wait(timeout=max(0.05, timeout)):
        return "timeout", None, None
    if "error" in box:
        return "error", None, box["error"]
    return "ok", box.get("value"), None


def enroll_bootstrap_generation_on_startup(
    host: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Enroll a higher baked bootstrap_generation offline during MCP startup.

    Honors ``TOKEN_USAGE_DISABLE_PREFS_WRITE`` and ``_TOKEN_USAGE_INVALID_PROFILE``;
    intentionally runs even when ``TOKEN_USAGE_DISABLE_SELF_UPDATE`` is set so
    manually installed recovery packages still lock out older generations.
    Returns a diagnostic string on error, or None on success / no-op.
    """
    environ = _env(env)
    if _env_str(environ, "_TOKEN_USAGE_INVALID_PROFILE"):
        return None
    disable_writes = _env_str(environ, "TOKEN_USAGE_DISABLE_PREFS_WRITE")
    if disable_writes and disable_writes.lower() not in ("0", "false", "no", "off"):
        return None
    try:
        rm = _load_local_module("release_manifest")
        ts = _load_local_module("trust_state")
        pinned = rm.production_trusted_keys()
        tpath = trust_state_path(host, environ)
        ts.enroll_bootstrap_generation(tpath, pinned, host=host, env=environ)
        return None
    except Exception as exc:
        return f"Could not enroll bootstrap generation offline: {exc}"


def clear_check_cache() -> None:
    """Forget cached update checks, managed-install checks, and reminder snoozes (useful in tests)."""
    _check_cache.clear()
    _managed_cache.clear()
    _reminder_dismissed_until.clear()


def _reminder_cache_key(host: str, env: Optional[Mapping[str, str]] = None) -> str:
    environ = _env(env)
    _host_config(host)
    return f"{host}|{state_dir(host, environ)}"


def dismiss_update_reminder(
    host: str,
    env: Optional[Mapping[str, str]] = None,
    duration_seconds: float = REMINDER_DISMISS_TTL_SECONDS,
) -> Dict[str, Any]:
    """Suppress in-panel update reminders in MCP server memory for ``duration_seconds``."""
    ttl = float(duration_seconds)
    if ttl <= 0:
        raise ValueError("duration_seconds must be positive.")
    key = _reminder_cache_key(host, env)
    mono_deadline = time.monotonic() + ttl
    wall_deadline = time.time() + ttl
    _reminder_dismissed_until[key] = (mono_deadline, wall_deadline)
    until_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall_deadline))
    return {
        "reminder_suppressed": True,
        "reminder_dismissed_until": until_iso,
    }


def reminder_dismissed_until(
    host: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the ISO-8601 UTC deadline while an in-memory reminder snooze is active, else None."""
    key = _reminder_cache_key(host, env)
    entry = _reminder_dismissed_until.get(key)
    if entry is None:
        return None
    mono_deadline, wall_deadline = entry
    if time.monotonic() >= mono_deadline:
        _reminder_dismissed_until.pop(key, None)
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall_deadline))


def _host_config(host: str) -> Dict[str, Any]:
    try:
        return HOSTS[host]
    except KeyError:
        raise ValueError(f"Unknown host {host!r}; expected one of {sorted(HOSTS)}") from None


def _env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return env if env is not None else os.environ


def _env_str(env: Mapping[str, str], key: str) -> Optional[str]:
    raw = env.get(key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _home(env: Mapping[str, str]) -> Path:
    for key in ("HOME", "USERPROFILE"):
        val = _env_str(env, key)
        if val:
            return Path(val)
    return Path.home()


def self_update_disabled(env: Optional[Mapping[str, str]] = None) -> bool:
    raw = _env_str(_env(env), "TOKEN_USAGE_DISABLE_SELF_UPDATE")
    return bool(raw) and raw.lower() not in ("0", "false", "no", "off")


def self_update_disabled_reason(env: Optional[Mapping[str, str]] = None) -> str:
    environ = _env(env)
    if _env_str(environ, "_TOKEN_USAGE_INVALID_PROFILE"):
        return "Self-update is disabled because the environment names an invalid profile directory."
    if _env_str(environ, "_TOKEN_USAGE_HOST_DISABLE_SELF_UPDATE"):
        return "Self-update is disabled by host.json (disable_self_update)."
    return "Self-update is disabled by TOKEN_USAGE_DISABLE_SELF_UPDATE."


def normalize_repo(raw: str) -> str:
    """Normalize and validate a GitHub 'owner/repo' string."""
    repo = raw.strip()
    for prefix in ("https://github.com/", "http://github.com/"):
        if repo.lower().startswith(prefix):
            repo = repo[len(prefix) :]
            break
    repo = repo.strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    parts = repo.split("/")
    if (
        len(parts) != 2
        or not all(_REPO_SEGMENT_RE.match(p) and p not in (".", "..") for p in parts)
    ):
        raise ValueError(f"Invalid GitHub repository {raw!r}; expected 'owner/repo'.")
    return f"{parts[0]}/{parts[1]}"


def normalize_ref(raw: str) -> str:
    """Validate a branch or tag name, which is placed directly in GitHub URLs."""
    if (
        not _REF_RE.fullmatch(raw)
        or ".." in raw
        or "//" in raw
        or raw[0] in "/."
        or raw[-1] in "/."
        or raw.endswith(".lock")
    ):
        raise ValueError(f"Invalid git ref {raw!r}; expected a branch or tag name.")
    return raw


def update_source(host: str, env: Optional[Mapping[str, str]] = None) -> Tuple[str, str]:
    """Return (owner/repo, release ref) to update from, honouring repo override.

    Dual-signed releases are always discovered from GitHub Releases (latest);
    non-default ``TOKEN_USAGE_UPDATE_REF`` values are unsupported and rejected.
    """
    environ = _env(env)
    cfg = _host_config(host)
    raw_repo = _env_str(environ, "TOKEN_USAGE_UPDATE_REPO") or cfg["repo"]
    repo = normalize_repo(raw_repo)
    raw_ref = _env_str(environ, "TOKEN_USAGE_UPDATE_REF")
    if raw_ref and raw_ref != DEFAULT_REF:
        raise ValueError(
            f"TOKEN_USAGE_UPDATE_REF={raw_ref!r} is not supported for verified releases; "
            "unset it or use TOKEN_USAGE_UPDATE_REPO to select a mirror of signed releases."
        )
    return repo, DEFAULT_REF


def _has_unsafe_path_chars(raw: str) -> bool:
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return True
    if len(raw) >= 2 and raw[0] in ("\\", "/") and raw[1] in ("\\", "/"):
        return True
    if ":" in raw:
        if not (len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/") and ":" not in raw[2:]):
            return True
    return False


def _is_strict_abs_path(raw: str) -> bool:
    if not raw or _has_unsafe_path_chars(raw):
        return False
    if os.name == "nt":
        return len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/")
    return raw.startswith("/")


def _validated_dir_path(raw: Optional[str], env: Mapping[str, str]) -> Optional[Path]:
    if not raw or "${" in raw or _has_unsafe_path_chars(raw):
        return None
    if raw == "~":
        expanded = str(_home(env))
    elif raw.startswith("~/") or raw.startswith("~\\"):
        rest = raw[2:]
        if rest.startswith(("/", "\\")):
            return None
        expanded = os.path.join(str(_home(env)), rest)
    elif raw.startswith("~"):
        return None
    else:
        expanded = raw
    if not _is_strict_abs_path(expanded):
        return None
    return Path(expanded)


def state_dir(host: str, env: Optional[Mapping[str, str]] = None) -> Path:
    environ = _env(env)
    explicit = _validated_dir_path(_env_str(environ, "TOKEN_USAGE_UPDATE_STATE_DIR"), environ)
    if explicit is not None:
        return explicit
    cfg = _host_config(host)
    for key in cfg.get("data_env", ()):
        # An unexpanded "${PLUGIN_DATA}" or relative/unsafe path is rejected.
        data_path = _validated_dir_path(_env_str(environ, key), environ)
        if data_path is not None:
            return data_path / "update"
    return _home(environ).joinpath(*cfg["data_subdir"])


def status_path(host: str, env: Optional[Mapping[str, str]] = None) -> Path:
    return state_dir(host, env) / "status.json"


def trust_state_path(host: str, env: Optional[Mapping[str, str]] = None) -> Path:
    """Path to the persisted release-trust state file, separate from status.json."""
    return state_dir(host, env) / "release-trust.json"


def _is_single_user_private_group(gid: int) -> bool:
    if not hasattr(os, "getuid") or pwd is None or grp is None:
        return False
    if gid != os.getgid():
        return False
    try:
        pw = pwd.getpwuid(os.getuid())
        gr = grp.getgrgid(gid)
    except KeyError:
        return False
    if gr.gr_name != pw.pw_name:
        return False
    return all(member == pw.pw_name for member in gr.gr_mem)


def _is_safe_cli_mode(st: os.stat_result) -> bool:
    if not hasattr(os, "getuid"):
        return True
    mode = st.st_mode
    if (mode & 0o002) != 0:
        return False
    if (mode & 0o020) == 0:
        return True
    if st.st_uid == os.getuid() and _is_single_user_private_group(st.st_gid):
        return True
    if sys.platform == "darwin" and grp is not None:
        try:
            if grp.getgrgid(st.st_gid).gr_name in ("admin", "wheel"):
                return True
        except KeyError:
            pass
    return False


def _trusted_binary_uids() -> set:
    if not hasattr(os, "getuid"):
        return {0}
    uids = {os.getuid(), 0}
    if sys.platform.startswith("linux"):
        try:
            uid_map = Path("/proc/self/uid_map").read_text(encoding="ascii")
            root_mapped = any(
                int(parts[1]) <= 0 < int(parts[1]) + int(parts[2])
                for parts in (line.split() for line in uid_map.splitlines())
                if len(parts) == 3
            )
            if not root_mapped:
                overflow = 65534
                try:
                    overflow = int(Path("/proc/sys/kernel/overflowuid").read_text(encoding="ascii").strip())
                except (OSError, ValueError):
                    pass
                uids.add(overflow)
        except (OSError, ValueError):
            pass
    return uids


def _is_trusted_binary_owner(resolved_path: str, st: os.stat_result) -> bool:
    """Return True when a CLI binary's owner is trusted on POSIX.

    Trusts the current user, root (and Linux userns overflowuid when host root
    is unmapped), plus non-interactive system UIDs (< 500 on macOS, < 1000 on
    other POSIX systems) when the target is read-only — either because it sits
    on a read-only mount (ST_RDONLY) or because both the binary and its parent
    directory have no write bits set and the parent is owned by a trusted or
    system UID (such as immutable FUSE or network tool mounts).
    """
    if not hasattr(os, "getuid"):
        return True
    trusted = _trusted_binary_uids()
    if st.st_uid in trusted:
        return True
    sys_uid_limit = 500 if sys.platform == "darwin" else 1000
    if not (0 <= st.st_uid < sys_uid_limit):
        return False
    if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
        try:
            if bool(os.statvfs(resolved_path).f_flag & os.ST_RDONLY):
                return True
        except OSError:
            pass
    if (st.st_mode & 0o222) == 0:
        parent = os.path.dirname(resolved_path)
        if parent:
            try:
                pst = os.stat(parent)
            except OSError:
                return False
            if (pst.st_mode & 0o222) == 0 and (
                pst.st_uid in trusted or 0 <= pst.st_uid < sys_uid_limit
            ):
                return True
    return False


def _validate_cli_binary_with_reason(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate that a CLI binary path is an absolute, safe, regular executable.

    Preserves `raw` (so multi-call shims like Volta/asdf/mise keep argv[0]),
    allows user/root symlinks and Windows AppExecLink/Scoop shims, permits
    Linux UPG 0775, macOS Homebrew admin/wheel binaries, and read-only
    system-owned binaries (on ST_RDONLY mounts or 0555 inside a 0555
    system/trusted directory), while rejecting UNC paths, world-writable
    targets/parents, and untrusted owners.
    """
    if not isinstance(raw, str) or not raw or len(raw) > 1024:
        return None, "invalid path"
    if _has_unsafe_path_chars(raw):
        return None, "unsafe path characters or UNC path"
    if not _is_strict_abs_path(raw):
        return None, "not an absolute path"
    try:
        resolved = os.path.realpath(raw)
        if _has_unsafe_path_chars(resolved):
            return None, "resolves to an unsafe or UNC path"
        st = os.stat(resolved)
    except OSError:
        return None, "cannot stat binary"
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        return None, "not an executable regular file"
    if hasattr(os, "getuid"):
        if not _is_trusted_binary_owner(resolved, st):
            return None, "owned by an untrusted user"
        if not _is_safe_cli_mode(st):
            return None, "unsafe permissions (group- or world-writable)"
        for parent_dir in {os.path.dirname(os.path.abspath(raw)), os.path.dirname(resolved)}:
            if not parent_dir:
                continue
            try:
                pst = os.stat(parent_dir)
            except OSError:
                return None, "cannot stat parent directory"
            if (pst.st_mode & 0o002) != 0 and not (pst.st_mode & stat.S_ISVTX):
                return None, f"parent directory {parent_dir} is world-writable"
    return raw, None


def _validate_cli_binary(raw: str) -> Optional[str]:
    """Validate that a CLI binary path is an absolute, safe, regular executable."""
    validated, _reason = _validate_cli_binary_with_reason(raw)
    return validated


def _find_cli_with_reason(host: str, env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[str], Optional[str]]:
    """Locate the host's plugin CLI, returning (cli_path, rejection_diagnostic)."""
    environ = _env(env)
    cfg = _host_config(host)
    rejected: Optional[str] = None
    for key in cfg["cli_env"]:
        explicit = _env_str(environ, key)
        if explicit:
            validated, reason = _validate_cli_binary_with_reason(explicit)
            if validated:
                return validated, None
            # Explicit override was invalid/untrusted; do not silently run it.
            return None, f"The `{cfg['cli']}` CLI at {explicit} (from {key}) was rejected ({reason})."
    found = shutil.which(cfg["cli"], path=environ.get("PATH"))
    if found:
        validated, reason = _validate_cli_binary_with_reason(found)
        if validated:
            return validated, None
        rejected = f"The `{cfg['cli']}` CLI was found at {found} but rejected ({reason})."
    home = _home(environ)
    for candidate in (
        home / ".local" / "bin" / cfg["cli"],
        home / f".{cfg['cli']}" / "local" / cfg["cli"],
        Path("/opt/homebrew/bin") / cfg["cli"],
        Path("/usr/local/bin") / cfg["cli"],
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            validated, reason = _validate_cli_binary_with_reason(str(candidate))
            if validated:
                return validated, None
            if rejected is None:
                rejected = f"The `{cfg['cli']}` CLI was found at {candidate} but rejected ({reason})."
    return None, rejected


def find_cli(host: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Locate the host's plugin CLI (agy / claude / codex)."""
    cli, _reason = _find_cli_with_reason(host, env)
    return cli


def parse_version(value: Any) -> Optional[Tuple[Tuple[int, ...], int]]:
    """Parse '1.4.0' / 'v1.4.0' / '1.4.0-beta.1' into a comparable tuple.

    Returns ``((major, minor, patch, ...), release_rank)`` where ``release_rank``
    is ``0`` for pre-release versions (containing ``-``) and ``1`` for final
    releases, so ``1.5.0-beta.1 < 1.5.0``.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lstrip("vV")
    text = text.split("+", 1)[0]
    is_prerelease = "-" in text
    text = text.split("-", 1)[0]
    parts = text.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    while len(nums) < 3:
        nums.append(0)
    return (tuple(nums), 0 if is_prerelease else 1)


def read_local_manifest(host: str, plugin_root: Path) -> Dict[str, Any]:
    manifest = Path(plugin_root) / _host_config(host)["manifest"]
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{manifest} does not contain a JSON object")
    return data


GITHUB_ALLOWED_ASSET_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "codeload.github.com",
    }
)
THUNK_ALLOWED_HOSTS = frozenset({"thunk.org"})
HTTP_PER_SOCKET_TIMEOUT_SECONDS = 3.0
MAX_REDIRECT_BODY_BYTES = 8192


def _validate_https_url(
    url: str,
    *,
    allowed_hosts: Optional[frozenset] = None,
    forbid_query_or_fragment: bool = False,
) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Refusing non-HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Refusing URL with embedded credentials")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Refusing URL without hostname")
    if parsed.port not in (None, 443):
        raise ValueError("Refusing non-443 HTTPS port")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"Refusing disallowed host {host!r}")
    if (forbid_query_or_fragment or host == "thunk.org") and (parsed.query or parsed.fragment):
        raise ValueError("Refusing URL with query string or fragment")
    return parsed


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS-only redirects, per-hop host allowlists, hop cap, and deadline."""

    def __init__(
        self,
        max_hops: int = MAX_REDIRECT_HOPS,
        *,
        allowed_hosts: Optional[frozenset] = None,
        forbid_query_or_fragment: bool = False,
        deadline: Optional[float] = None,
    ):
        self._max_hops = max_hops
        self._hops = 0
        self._allowed_hosts = allowed_hosts
        self._forbid_query_or_fragment = forbid_query_or_fragment
        self._deadline = deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        # Bound and close intermediate redirect response body promptly.
        if fp is not None:
            try:
                fp.read(MAX_REDIRECT_BODY_BYTES)
            except OSError:
                pass
            try:
                fp.close()
            except OSError:
                pass
        self._hops += 1
        if self._hops > self._max_hops:
            raise urllib.error.URLError(f"Too many redirects (>{self._max_hops})")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise urllib.error.URLError("HTTP request deadline exceeded")
        # Resolve relative redirects against the previous URL before validating.
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            old_parsed = urllib.parse.urlsplit(req.full_url)
            new_parsed = _validate_https_url(
                resolved,
                allowed_hosts=self._allowed_hosts,
                forbid_query_or_fragment=self._forbid_query_or_fragment,
            )
        except ValueError as exc:
            raise urllib.error.URLError(str(exc)) from None
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is None:
            return None
        if (old_parsed.hostname or "").lower() != (new_parsed.hostname or "").lower():
            for hdr in ("Authorization", "Cookie", "Proxy-Authorization"):
                redirected.remove_header(hdr)
        return redirected


def _fetch_https_only(
    url: str,
    max_bytes: int,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    *,
    allowed_hosts: Optional[frozenset] = None,
    forbid_query_or_fragment: bool = False,
    per_socket_timeout: float = HTTP_PER_SOCKET_TIMEOUT_SECONDS,
    deadline: Optional[float] = None,
) -> bytes:
    """Fetch HTTPS bytes bounded by max_bytes, per-hop origin policy, and monotonic deadline."""
    _validate_https_url(
        url,
        allowed_hosts=allowed_hosts,
        forbid_query_or_fragment=forbid_query_or_fragment,
    )
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(0.1, timeout))
    remaining = eff_deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("HTTP request deadline exceeded")
    sock_timeout = max(0.1, min(per_socket_timeout, remaining))
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "token-usage-plugin-updater"},
    )
    opener = urllib.request.build_opener(
        _HttpsOnlyRedirectHandler(
            MAX_REDIRECT_HOPS,
            allowed_hosts=allowed_hosts,
            forbid_query_or_fragment=forbid_query_or_fragment,
            deadline=eff_deadline,
        )
    )
    with opener.open(req, timeout=sock_timeout) as resp:  # noqa: S310
        chunks: List[bytes] = []
        total = 0
        read_fn = resp.read1 if hasattr(resp, "read1") else resp.read
        raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        while True:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("HTTP request deadline exceeded")
            if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                try:
                    raw_sock.settimeout(max(0.05, min(per_socket_timeout, rem)))
                except OSError:
                    pass
            chunk = read_fn(65536)
            if not chunk:
                break
            if time.monotonic() > eff_deadline:
                raise TimeoutError("HTTP request deadline exceeded")
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Response from {url} exceeds {max_bytes} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def release_envelope_url(repo: str) -> str:
    return f"https://github.com/{repo}/releases/latest/download/token-usage-release.json"


def release_asset_url(repo: str, filename: str, *, version: Optional[str] = None) -> str:
    if not version:
        raise ValueError("release version is required to construct a deterministic release asset URL")
    return f"https://github.com/{repo}/releases/download/v{version}/{filename}"


def _stage_helper_workspace(work_dir: Path, scripts_dir: Optional[Path] = None) -> Path:
    """Copy self_update and trusted verifier modules into a private workspace.

    Running ``python -I`` from this private copy keeps verification isolated
    from the plugin directory being replaced (even after uninstall deletes it).
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    src_dir = Path(scripts_dir) if scripts_dir is not None else Path(__file__).resolve().parent
    helper = work_dir / "self_update_helper.py"
    shutil.copy2(src_dir / "self_update.py" if (src_dir / "self_update.py").is_file() else Path(__file__).resolve(), helper)

    required_modules = ("release_manifest.py", "signature_verify.py", "trust_state.py")
    for name in required_modules:
        src = src_dir / name
        if not src.is_file():
            raise UpdateError(f"Trusted verification module is missing: {src}")
        shutil.copy2(src, work_dir / name)

    vendor_src = src_dir / "_vendor"
    vendor_dst = work_dir / "_vendor"
    vendor_dst.mkdir(parents=True, exist_ok=True)
    for vname in ("ed25519.py", "mldsa.py"):
        src = vendor_src / vname
        if not src.is_file():
            raise UpdateError(f"Trusted vendored verifier is missing: {src}")
        shutil.copy2(src, vendor_dst / vname)

    return helper


_LOAD_LOCAL_LOCK = threading.RLock()


def _load_local_module(module_name: str, base_dir: Optional[Path] = None) -> Any:
    """Load a trusted sibling module by absolute path (safe under python -I)."""
    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
    path = (root / f"{module_name}.py").resolve()
    if not path.is_file():
        raise UpdateError(f"Trusted module {module_name!r} is missing at {path}")
    with _LOAD_LOCAL_LOCK:
        existing = sys.modules.get(module_name)
        if existing is not None:
            ex_file = getattr(existing, "__file__", None)
            if isinstance(ex_file, str):
                try:
                    if Path(ex_file).resolve() == path:
                        return existing
                except OSError:
                    pass
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise UpdateError(f"Could not load trusted module {module_name!r} from {path}")
        mod = importlib.util.module_from_spec(spec)
        had_prev = module_name in sys.modules
        prev_mod = sys.modules.get(module_name)
        sys.modules[module_name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            if had_prev:
                sys.modules[module_name] = prev_mod  # type: ignore[assignment]
            else:
                sys.modules.pop(module_name, None)
            raise
        return mod


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _pid_alive_windows(pid: int) -> bool:
    """Non-destructive Windows process liveness check via OpenProcess + GetExitCodeProcess.

    Unlike os.kill(pid, 0) on Windows (which can terminate the target process),
    this only queries the process handle.
    """
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.GetLastError()  # type: ignore[attr-defined]
        return err == ERROR_ACCESS_DENIED
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _pid_alive_windows(pid)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_status(host: str, env: Optional[Mapping[str, str]] = None) -> Optional[Dict[str, Any]]:
    path = status_path(host, env)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("state") == "running":
        started = data.get("started_epoch")
        age = time.time() - started if isinstance(started, (int, float)) else 0.0
        pid = data.get("pid")
        # The helper records its own pid as soon as it starts; allow a short
        # grace period before treating a missing pid as a dead helper.
        dead = (not _pid_alive(pid)) if isinstance(pid, int) else age > STARTUP_GRACE_SECONDS
        if age > STALE_RUNNING_SECONDS or dead:
            data["state"] = "failed"
            data["message"] = "The update helper stopped before it finished."
    return data


def _write_status(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(str(path.parent), 0o700)
    except FileExistsError:
        pass
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _rotate_log_if_needed(log_path: Path, max_bytes: int = MAX_LOG_BYTES) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            os.replace(log_path, log_path.with_name(log_path.name + ".old"))
    except OSError:
        pass


_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_REPARSE_TAG_SYMLINK = 0xA000000C
_WIN_LOCK_ERRORS = (32, 33)  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return tag in (_REPARSE_TAG_MOUNT_POINT, _REPARSE_TAG_SYMLINK)


def _is_symlink_or_junction_path(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return _is_reparse_or_symlink(st)


def _validated_profile_root(env: Mapping[str, str], env_var: str, default_subdir: str) -> Tuple[Optional[Path], Optional[str]]:
    raw = _env_str(env, env_var)
    if raw is None:
        return _home(env) / default_subdir, None
    resolved = _validated_dir_path(raw, env)
    if resolved is None:
        return None, f"Invalid {env_var} directory {raw!r}; refusing to fall back to default profile."
    return resolved, None


class UpdateLockBusyError(BlockingIOError):
    """Raised when the serialized update/trust lock cannot be acquired in time."""


@contextlib.contextmanager
def _start_lock(
    sdir: Path,
    *,
    timeout: float = 1.5,
    nonblocking: bool = False,
) -> Iterator[None]:
    """Acquire the single serialized cross-process lock for trust & activation.

    Uses ``O_NOFOLLOW``, reparse-point checks, and regular-file/single-link
    checks to refuse symlinked, junctioned, or hard-linked lock paths.
    Distinguishes lock contention (``UpdateLockBusyError``) from
    filesystem/permission I/O errors (``OSError``).
    """
    sdir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(str(sdir), 0o700)
    except FileExistsError:
        pass
    if _is_symlink_or_junction_path(sdir):
        raise OSError(f"Update state directory must not be a symlink or junction: {sdir}")
    lock_path = sdir / ".update.lock"
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if fcntl is not None:
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                raise OSError(f"Update lock path is not a regular file: {lock_path}")
            if st.st_nlink != 1:
                raise OSError(f"Update lock path has unexpected link count ({st.st_nlink}): {lock_path}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise OSError(f"Update lock path is not owned by the current user: {lock_path}")
            deadline = time.monotonic() + (0.0 if nonblocking else max(0.0, timeout))
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        raise
                    if nonblocking or time.monotonic() >= deadline:
                        raise UpdateLockBusyError("Update state lock is busy") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)
        return
    if msvcrt is not None:
        if _is_symlink_or_junction_path(lock_path):
            raise OSError(f"Update lock path must not be a symlink or junction: {lock_path}")
        # msvcrt.locking locks a 1-byte region starting at the current file offset.
        # Retry only genuine lock-contention errors so I/O/permission failures surface.
        with open(lock_path, "a+b") as fh:
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
            fh.seek(0)
            deadline = time.monotonic() + (0.0 if nonblocking else max(0.0, timeout))
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    winerr = getattr(exc, "winerror", None)
                    is_busy = (
                        exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
                        or winerr in _WIN_LOCK_ERRORS
                    )
                    if not is_busy:
                        raise
                    if nonblocking or time.monotonic() >= deadline:
                        raise UpdateLockBusyError("Update state lock is busy") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        return
    yield


# ---------------------------------------------------------------------------
# Install-location checks (refuse to clobber a development checkout)
# ---------------------------------------------------------------------------


def _run(cmd: Sequence[str], runner: Optional[Runner] = None, timeout: int = 60) -> "subprocess.CompletedProcess[str]":
    run = runner or subprocess.run
    return run(
        list(cmd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _same_path(a: Any, b: Path) -> bool:
    if not isinstance(a, str) or not a:
        return False
    try:
        return Path(a).expanduser().resolve() == Path(b).resolve()
    except OSError:
        return False


def local_marketplace_dir(host: str, env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Return the per-profile private local marketplace directory for Claude/Codex."""
    environ = _env(env)
    if host == "claude":
        cfg_dir = _validated_dir_path(_env_str(environ, "CLAUDE_CONFIG_DIR"), environ) or (_home(environ) / ".claude")
        return cfg_dir / "plugins" / "local-marketplaces" / "teds-token-usage"
    if host == "codex":
        codex_home = _validated_dir_path(_env_str(environ, "CODEX_HOME"), environ) or (_home(environ) / ".codex")
        return codex_home / "plugins" / "local-marketplaces" / "teds-token-usage"
    return None


SUPPORTED_MARKETPLACE = "teds-token-usage"
MANAGED_CHECK_TIMEOUT_SECONDS = 5


def _extract_json_list(data: Any, *wrapper_keys: str) -> Optional[List[Any]]:
    """Return a list from raw JSON array or known dict wrapper keys, else None."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in wrapper_keys:
            if key in data and isinstance(data[key], list):
                return data[key]
    return None


def _is_git_checkout(
    path: Path,
    *,
    stop_dirs: Sequence[Path] = (),
    allow_root_git_dir: bool = False,
) -> bool:
    """Return True if path sits inside a Git repository, worktree, or monorepo checkout.

    Stops ancestor walks before entering any proven host-managed plugin root in
    ``stop_dirs`` so a dotfiles repo at ``$HOME/.git`` never blocks updates of
    host-installed plugins. When ``allow_root_git_dir`` is True (for an exact
    canonical host-managed agy/codex install with a matching registration), a
    copied ``.git`` directory at ``resolved`` itself is tolerated while any
    ``.git`` file (worktree) or ancestor ``.git`` is still rejected.
    """
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    stops = set()
    for d in stop_dirs:
        try:
            stops.add(Path(d).resolve())
        except OSError:
            pass
    for idx, candidate in enumerate((resolved, *resolved.parents)):
        if candidate in stops:
            return False
        git_marker = candidate / ".git"
        if idx == 0 and allow_root_git_dir and git_marker.is_dir() and not _is_symlink_or_junction_path(git_marker):
            continue
        if git_marker.is_dir() or git_marker.is_file():
            return True
    return False


def _is_allowed_host_managed_git_root(
    host: str,
    root: Path,
    environ: Mapping[str, str],
    details: Mapping[str, Any],
) -> bool:
    """True only when root is the exact canonical host-managed destination for agy/codex."""
    if _is_symlink_or_junction_path(root):
        return False
    try:
        resolved = root.resolve()
    except OSError:
        return False
    if host == "agy":
        expected = (_home(environ) / ".gemini" / "config" / "plugins" / PLUGIN_NAME).resolve()
        return resolved == expected and _same_path(details.get("path"), expected)
    if host == "codex":
        codex_home, err = _validated_profile_root(environ, "CODEX_HOME", ".codex")
        if err or codex_home is None:
            return False
        active_ver = details.get("version")
        if not isinstance(active_ver, str) or not active_ver.strip():
            return False
        expected = (
            codex_home / "plugins" / "cache" / SUPPORTED_MARKETPLACE / PLUGIN_NAME / active_ver.strip()
        ).resolve()
        return resolved == expected
    return False


def _host_managed_stop_dirs(host: str, environ: Mapping[str, str]) -> List[Path]:
    """Return parent directories above which host-managed installs shouldn't walk for .git."""
    stops: List[Path] = []
    if host == "agy":
        stops.append(_home(environ) / ".gemini" / "config" / "plugins")
    elif host == "claude":
        cfg_dir = _validated_dir_path(_env_str(environ, "CLAUDE_CONFIG_DIR"), environ) or (_home(environ) / ".claude")
        stops.append(cfg_dir / "plugins" / "cache")
        stops.append(cfg_dir / "plugins" / "local-marketplaces")
        stops.append(cfg_dir / "plugins")
    elif host == "codex":
        codex_home = _validated_dir_path(_env_str(environ, "CODEX_HOME"), environ) or (_home(environ) / ".codex")
        stops.append(codex_home / "plugins" / "cache")
        stops.append(codex_home / "plugins" / "local-marketplaces")
        stops.append(codex_home / "plugins")
    stops.append(_home(environ))
    return stops


_ALLOWED_EXTRA_FILENAMES = frozenset({".DS_Store", ".orphaned_at", ".in-progress"})
_ALLOWED_EXTRA_TOP_DIRS = frozenset({".git"})


def _is_ignored_host_extra(rel_parts: Tuple[str, ...]) -> bool:
    if not rel_parts:
        return False
    if rel_parts[0] in _ALLOWED_EXTRA_TOP_DIRS:
        return True
    if "__pycache__" in rel_parts:
        return True
    name = rel_parts[-1]
    if name in _ALLOWED_EXTRA_FILENAMES or name.endswith(".pyc"):
        return True
    return False


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_installed_files_match(staged_root: Path, active_root: Path) -> Tuple[bool, str]:
    """Compare installed files against staged output, allowing host metadata additions."""
    staged = Path(staged_root)
    active = Path(active_root)
    if not staged.is_dir():
        return False, f"Staged directory is missing: {staged}"
    if not active.is_dir():
        return False, f"Active installed directory is missing: {active}"

    staged_files: Dict[Tuple[str, ...], Path] = {}
    for cur, dirs, files in os.walk(staged):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        cur_p = Path(cur)
        for fname in sorted(files):
            if fname.endswith(".pyc") or fname == ".DS_Store":
                continue
            fp = cur_p / fname
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(staged).parts
            staged_files[rel] = fp

    active_files: Dict[Tuple[str, ...], Path] = {}
    for cur, dirs, files in os.walk(active):
        cur_p = Path(cur)
        rel_dir = cur_p.relative_to(active).parts
        if rel_dir and rel_dir[0] in _ALLOWED_EXTRA_TOP_DIRS:
            dirs[:] = []
            continue
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and (rel_dir or d not in _ALLOWED_EXTRA_TOP_DIRS))
        for fname in sorted(files):
            fp = cur_p / fname
            rel = fp.relative_to(active).parts
            if _is_ignored_host_extra(rel):
                continue
            active_files[rel] = fp

    missing = sorted("/".join(r) for r in staged_files.keys() - active_files.keys())
    if missing:
        return False, f"Active installation at {active} is missing staged file(s): {', '.join(missing[:5])}"
    extra = sorted("/".join(r) for r in active_files.keys() - staged_files.keys())
    if extra:
        return False, f"Active installation at {active} contains unexpected file(s): {', '.join(extra[:5])}"
    for rel, s_fp in sorted(staged_files.items()):
        a_fp = active_files[rel]
        if a_fp.is_symlink() or not a_fp.is_file():
            return False, f"Active installation entry is not a regular file: {'/'.join(rel)}"
        try:
            if s_fp.stat().st_size != a_fp.stat().st_size or _file_sha256(s_fp) != _file_sha256(a_fp):
                return False, f"Active installation file differs from staged output: {'/'.join(rel)}"
        except OSError as exc:
            return False, f"Could not compare installed file {'/'.join(rel)}: {exc}"
    return True, ""


def _codex_cache_dir(env: Mapping[str, str]) -> Path:
    codex_home, err = _validated_profile_root(env, "CODEX_HOME", ".codex")
    if err or codex_home is None:
        raise ValueError(err or "Invalid CODEX_HOME")
    return (codex_home / "plugins" / "cache").resolve()


def _claude_entry_marketplace(entry: Mapping[str, Any], default_mp: str = "") -> str:
    pid = entry.get("id")
    if isinstance(pid, str) and "@" in pid:
        return pid.split("@", 1)[1]
    return default_mp


def _claude_entry_plugin_name(entry: Mapping[str, Any]) -> Optional[str]:
    pid = entry.get("id")
    if not isinstance(pid, str) or not pid:
        return None
    return pid.split("@", 1)[0]


def _query_host_inventory(
    host: str,
    env: Mapping[str, str],
    run_cmd: Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"],
    *,
    marketplace: str = SUPPORTED_MARKETPLACE,
    include_marketplaces: bool = False,
) -> Dict[str, Any]:
    """Query host CLI registration (and optionally marketplaces) as one snapshot."""
    cfg = _host_config(host)
    if host == "codex":
        list_args = ["plugin", "list", "--marketplace", marketplace, "--json"]
    else:
        list_args = ["plugin", "list", "--json"]
    inv: Dict[str, Any] = {
        "ok": False,
        "error": "",
        "entries": [],
        "plugin_entries": [],
        "other_plugins_in_marketplace": [],
        "marketplaces": None,
        "marketplace_ok": not include_marketplaces,
        "marketplace_error": "",
    }
    try:
        proc = run_cmd(list_args)
    except (OSError, subprocess.SubprocessError, UpdateError) as exc:
        inv["error"] = f"Could not run `{' '.join(list_args)}`: {exc}"
        return inv
    if proc.returncode != 0:
        inv["error"] = (
            f"`{cfg['cli']} {' '.join(list_args)}` failed: "
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
        return inv
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        inv["error"] = f"`{cfg['cli']} plugin list --json` did not return JSON."
        return inv
    wrapper_keys = ("installed", "plugins") if host == "codex" else ("plugins", "installed")
    listed = _extract_json_list(parsed, *wrapper_keys)
    if listed is None:
        inv["error"] = f"`{cfg['cli']} plugin list --json` returned an unexpected JSON shape."
        return inv

    entries = [e for e in listed if isinstance(e, dict)]
    inv["ok"] = True
    inv["entries"] = entries
    if host == "agy":
        inv["plugin_entries"] = [e for e in entries if e.get("name") == PLUGIN_NAME]
    elif host == "claude":
        inv["plugin_entries"] = [e for e in entries if _claude_entry_plugin_name(e) == PLUGIN_NAME]
        inv["other_plugins_in_marketplace"] = [
            e for e in entries
            if _claude_entry_plugin_name(e) not in (None, PLUGIN_NAME)
            and _claude_entry_marketplace(e) == marketplace
        ]
    elif host == "codex":
        plugin_id = f"{PLUGIN_NAME}@{marketplace}"
        inv["plugin_entries"] = [e for e in entries if e.get("pluginId") == plugin_id]
        inv["other_plugins_in_marketplace"] = [
            e for e in entries
            if isinstance(e.get("pluginId"), str)
            and e["pluginId"].endswith(f"@{marketplace}")
            and e["pluginId"] != plugin_id
        ]

    if include_marketplaces and host in ("claude", "codex"):
        mp_args = ["plugin", "marketplace", "list", "--json"]
        try:
            mp_proc = run_cmd(mp_args)
        except (OSError, subprocess.SubprocessError, UpdateError) as exc:
            inv["marketplace_error"] = f"Could not run `{' '.join(mp_args)}`: {exc}"
            return inv
        if mp_proc.returncode != 0:
            inv["marketplace_error"] = (
                f"`{cfg['cli']} {' '.join(mp_args)}` failed: "
                f"{(mp_proc.stderr or mp_proc.stdout).strip()[:300]}"
            )
            return inv
        try:
            mp_parsed = json.loads(mp_proc.stdout)
        except ValueError:
            inv["marketplace_error"] = f"`{cfg['cli']} plugin marketplace list --json` did not return JSON."
            return inv
        mp_list = _extract_json_list(mp_parsed, "marketplaces")
        if mp_list is None:
            inv["marketplace_error"] = (
                f"`{cfg['cli']} plugin marketplace list --json` returned an unexpected JSON shape."
            )
            return inv
        inv["marketplaces"] = [m for m in mp_list if isinstance(m, dict)]
        inv["marketplace_ok"] = True
    return inv


def _claude_entry_workspace(entry: Mapping[str, Any]) -> Optional[str]:
    for key in ("projectPath", "workspacePath", "cwd"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _resolve_active_registration(
    host: str,
    inventory: Mapping[str, Any],
    plugin_root: Path,
    env: Mapping[str, str],
    *,
    marketplace: str = SUPPORTED_MARKETPLACE,
    scope: Optional[str] = None,
    cli_cwd: Optional[str] = None,
    expected_version: Optional[str] = None,
    expected_mp_dir: Optional[Path] = None,
    expected_read_from: Optional[Path] = None,
    require_cache_exists: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Resolve and validate the single active host registration for plugin_root."""
    cfg = _host_config(host)
    if not inventory.get("ok"):
        return False, str(inventory.get("error") or f"Could not inspect {cfg['display']} registrations."), {}
    root = Path(plugin_root).resolve()

    if host == "agy":
        plugin_entries = inventory["plugin_entries"]
        matched = [e for e in plugin_entries if _same_path(e.get("path"), root)]
        if len(plugin_entries) > 1 or len(matched) > 1:
            return (
                False,
                f"Ambiguous Antigravity registrations found for {PLUGIN_NAME}; refusing automatic update.",
                {},
            )
        if not matched:
            return (
                False,
                f"This copy ({root}) is not the {cfg['display']}-installed plugin; it looks like a development "
                "checkout, so it is not updated automatically.",
                {},
            )
        entry = matched[0]
        if expected_version is not None and entry.get("version") != expected_version:
            return (
                False,
                f"Antigravity reported {PLUGIN_NAME} version {entry.get('version')!r}, expected {expected_version!r}.",
                {},
            )
        return True, "", {
            "plugin_id": PLUGIN_NAME,
            "version": entry.get("version"),
            "path": entry.get("path"),
            "entry": entry,
        }

    if host == "codex":
        cache = _codex_cache_dir(env)
        try:
            rel = root.relative_to(cache)
        except ValueError:
            return False, f"This copy ({root}) is not under {cache}; it looks like a development checkout.", {}
        parts = rel.parts
        if len(parts) < 2 or parts[1] != PLUGIN_NAME:
            return False, f"Unexpected Codex plugin cache path {root}.", {}
        path_mp = parts[0]
        if path_mp != marketplace:
            return (
                False,
                f"Unsupported Codex marketplace {path_mp!r}; expected {marketplace!r}.",
                {},
            )
        if not root.is_dir():
            return False, f"Codex plugin cache directory does not exist: {root}.", {}
        plugin_id = f"{PLUGIN_NAME}@{marketplace}"
        matched = inventory["plugin_entries"]
        if not matched:
            return False, f"Codex does not report {plugin_id} as installed (stale cache at {root}).", {}
        if len(matched) > 1:
            return False, f"Ambiguous Codex registrations found for {plugin_id}; refusing automatic update.", {}
        if inventory.get("other_plugins_in_marketplace"):
            others = ", ".join(str(e.get("pluginId")) for e in inventory["other_plugins_in_marketplace"])
            return (
                False,
                f"Codex marketplace {marketplace!r} is shared with other plugin(s) ({others}); "
                "refusing automatic marketplace replacement.",
                {},
            )
        entry = matched[0]
        if expected_version is not None and entry.get("version") != expected_version:
            return (
                False,
                f"Codex reported {plugin_id} version {entry.get('version')!r}, expected {expected_version!r}.",
                {},
            )
        src_info = entry.get("marketplaceSource")
        if expected_mp_dir is not None:
            if not (
                isinstance(src_info, dict)
                and src_info.get("sourceType") == "local"
                and _same_path(src_info.get("source"), expected_mp_dir)
            ):
                return (
                    False,
                    f"Codex reported {plugin_id} with marketplaceSource {src_info!r}, "
                    f"expected local source {expected_mp_dir}.",
                    {},
                )
        cache_path: Optional[Path] = None
        if isinstance(entry.get("cachePath"), str) and entry["cachePath"]:
            cache_path = Path(entry["cachePath"]).expanduser()
        elif isinstance(entry.get("source"), dict) and isinstance(entry["source"].get("path"), str):
            cache_path = Path(entry["source"]["path"]).expanduser()
        elif isinstance(entry.get("version"), str) and entry["version"]:
            cache_path = cache / marketplace / PLUGIN_NAME / entry["version"]
        if require_cache_exists and (cache_path is None or not cache_path.is_dir()):
            return (
                False,
                f"Codex reported {plugin_id} as installed, but cache directory {cache_path} does not exist.",
                {},
            )
        return True, "", {
            "marketplace": marketplace,
            "plugin_id": plugin_id,
            "version": entry.get("version"),
            "marketplace_source": src_info,
            "cache_path": cache_path,
            "entry": entry,
        }

    # Claude Code
    plugin_entries = inventory["plugin_entries"]
    if not plugin_entries:
        return (
            False,
            f"This copy ({root}) is not the {cfg['display']}-installed plugin; it looks like a development "
            "checkout, so it is not updated automatically.",
            {},
        )
    # Check marketplace membership across all token-usage entries before matching paths.
    mp_matched = [
        e for e in plugin_entries
        if _claude_entry_marketplace(e, cfg.get("marketplace", "")) == marketplace
    ]
    path_matched = []
    for entry in plugin_entries:
        matches_install = _same_path(entry.get("installPath"), root)
        matches_read_from = bool(entry.get("readFromFolder")) and _same_path(entry.get("readFromFolder"), root)
        if not (matches_install or matches_read_from):
            continue
        if scope and entry.get("scope") != scope:
            continue
        path_matched.append(entry)
    if not path_matched:
        return (
            False,
            f"This copy ({root}) is not the {cfg['display']}-installed plugin; it looks like a development "
            "checkout, so it is not updated automatically.",
            {},
        )
    # Refuse unsupported marketplaces before multi-scope checks so callers see the exact reason.
    for entry in path_matched:
        entry_mp = _claude_entry_marketplace(entry, cfg.get("marketplace", ""))
        if entry_mp != marketplace:
            return (
                False,
                f"Unsupported Claude Code marketplace {entry_mp!r}; expected {marketplace!r}.",
                {},
            )
    if len(mp_matched) > 1 or len(plugin_entries) > 1 or len(path_matched) > 1:
        scopes_desc = ", ".join(
            f"{e.get('id') or PLUGIN_NAME} (scope={e.get('scope') or 'unknown'})" for e in plugin_entries
        )
        return (
            False,
            f"Multiple Claude Code registrations exist for {PLUGIN_NAME} ({scopes_desc}); "
            "refusing automatic update to avoid modifying another scope or losing CLAUDE_PLUGIN_DATA. "
            "Keep one installation by removing extra scopes with "
            "`claude plugin uninstall --keep-data token-usage@teds-token-usage --scope <scope>`.",
            {},
        )
    if inventory.get("other_plugins_in_marketplace"):
        others = ", ".join(str(e.get("id")) for e in inventory["other_plugins_in_marketplace"])
        return (
            False,
            f"Claude Code marketplace {marketplace!r} is shared with other plugin(s) ({others}); "
            "refusing automatic update or marketplace replacement.",
            {},
        )
    entry = path_matched[0]
    ws = _claude_entry_workspace(entry)
    if ws and cli_cwd and entry.get("scope") in ("project", "local") and not _same_path(ws, Path(cli_cwd)):
        return (
            False,
            f"Claude Code registration scope {entry.get('scope')!r} belongs to workspace {ws}, "
            f"not current directory {cli_cwd}; refusing automatic update.",
            {},
        )
    if expected_version is not None and entry.get("version") != expected_version:
        return (
            False,
            f"Claude Code reported {entry.get('id')} version {entry.get('version')!r}, expected {expected_version!r}.",
            {},
        )
    if expected_read_from is not None:
        rf = entry.get("readFromFolder")
        if not rf or not _same_path(rf, expected_read_from):
            return (
                False,
                f"Claude Code reported {entry.get('id')} readFromFolder {rf!r}, "
                f"expected {expected_read_from}.",
                {},
            )
    return True, "", {
        "plugin_id": entry.get("id"),
        "marketplace": _claude_entry_marketplace(entry, cfg.get("marketplace", "")),
        "scope": entry.get("scope"),
        "version": entry.get("version"),
        "install_path": entry.get("installPath"),
        "read_from_folder": entry.get("readFromFolder"),
        "entry": entry,
    }


def _claude_release_keep_names(
    inventory: Mapping[str, Any],
    releases_dir: Path,
    *extra_names: Optional[str],
) -> Optional[List[str]]:
    """Collect every release directory referenced by host inventory plus extra_names.

    Returns None when the inventory snapshot is incomplete so callers skip pruning.
    """
    if not inventory.get("ok"):
        return None
    keep: List[str] = [n for n in extra_names if n]
    try:
        rel_resolved = releases_dir.resolve()
    except OSError:
        return None
    for entry in inventory.get("entries", []):
        if not isinstance(entry, dict):
            continue
        rf = entry.get("readFromFolder")
        if not isinstance(rf, str) or not rf:
            continue
        try:
            rf_resolved = Path(rf).expanduser().resolve()
            rel = rf_resolved.relative_to(rel_resolved)
        except (OSError, ValueError):
            continue
        if rel.parts:
            keep.append(rel.parts[0])
    return keep


def managed_install(
    host: str,
    plugin_root: Path,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Runner] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Return (ok, reason, details): is plugin_root the host-managed install?

    Updating a plugin that was loaded from a source checkout (workspace
    discovery, --plugin-dir, a Git checkout/worktree, or a monorepo root)
    would replace the published copy instead, or delete the user's work, so
    it is refused. Copied ``.git`` directories placed inside the exact
    canonical host-managed destination by Antigravity or Codex quick installs
    are permitted when the active registration matches.
    """
    environ = _env(env)
    cfg = _host_config(host)
    root = Path(plugin_root).resolve()
    if host == "claude":
        _, prof_err = _validated_profile_root(environ, "CLAUDE_CONFIG_DIR", ".claude")
        if prof_err:
            return False, prof_err, {}
    elif host == "codex":
        _, prof_err = _validated_profile_root(environ, "CODEX_HOME", ".codex")
        if prof_err:
            return False, prof_err, {}

    cli, cli_reason = _find_cli_with_reason(host, environ)
    if not cli:
        return (
            False,
            cli_reason or f"The `{cfg['cli']}` CLI was not found on PATH (set {cfg['cli_env'][0]}).",
            {},
        )

    if host == "codex":
        # Fast path-layout rejection before invoking the CLI.
        cache = _codex_cache_dir(environ)
        try:
            rel = root.relative_to(cache)
        except ValueError:
            return False, f"This copy ({root}) is not under {cache}; it looks like a development checkout.", {"cli": cli}
        parts = rel.parts
        if len(parts) < 2 or parts[1] != PLUGIN_NAME:
            return False, f"Unexpected Codex plugin cache path {root}.", {"cli": cli}
        if parts[0] != SUPPORTED_MARKETPLACE:
            return (
                False,
                f"Unsupported Codex marketplace {parts[0]!r}; expected {SUPPORTED_MARKETPLACE!r}.",
                {"cli": cli},
            )
        if not root.is_dir():
            return False, f"Codex plugin cache directory does not exist: {root}.", {"cli": cli}

    inv = _query_host_inventory(
        host,
        environ,
        lambda cmd_args: _run([cli, *cmd_args], runner=runner, timeout=MANAGED_CHECK_TIMEOUT_SECONDS),
    )
    ok, reason, details = _resolve_active_registration(host, inv, root, environ)
    details["cli"] = cli
    stop_dirs = _host_managed_stop_dirs(host, environ)
    allow_root_git = ok and _is_allowed_host_managed_git_root(host, Path(plugin_root), environ, details)
    if _is_git_checkout(root, stop_dirs=stop_dirs, allow_root_git_dir=allow_root_git):
        return (
            False,
            f"This copy ({root}) is inside a Git checkout or worktree; refusing automatic update.",
            {"cli": cli},
        )
    return ok, reason, details


# ---------------------------------------------------------------------------
# Checking for updates
# ---------------------------------------------------------------------------


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _compare_with_thunk(
    *,
    host: str,
    repo: str,
    installed_version: Optional[str],
    environ: Mapping[str, str],
    fetch: Optional[Fetcher] = None,
    timeout: float = COMPARE_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Fetch GitHub & thunk.org concurrently under one deadline, verify serially.

    Sends zero query parameters, profile identifiers, or local version headers
    to thunk.org. Compares authenticated ``transition_digests`` at shared epochs
    before ranking sequences, persists confirmed authenticated conflicts under
    lock, and never initiates an install.
    """
    rm = _load_local_module("release_manifest")
    ts = _load_local_module("trust_state")
    pinned = rm.production_trusted_keys()
    tpath = trust_state_path(host, environ)
    ts.enroll_bootstrap_generation(tpath, pinned, host=host, env=environ)
    existing_rec = ts.read_trust_record(tpath, host=host, env=environ)
    start_keys, known_td = ts.resolve_starting_keys(pinned, existing_rec)

    gh_url = release_envelope_url(repo)
    thunk_url = rm.PRODUCTION_THUNK_MANIFEST_URL
    deadline = time.monotonic() + max(0.1, timeout)

    def _fetch_one(url: str, *, is_thunk: bool) -> Tuple[Optional[bytes], Optional[str]]:
        try:
            if fetch is not None:
                return fetch(url, rm.MAX_ENVELOPE_BYTES), None
            if is_thunk:
                return (
                    _fetch_https_only(
                        url,
                        rm.MAX_ENVELOPE_BYTES,
                        allowed_hosts=THUNK_ALLOWED_HOSTS,
                        forbid_query_or_fragment=True,
                        deadline=deadline,
                    ),
                    None,
                )
            return (
                _fetch_https_only(
                    url,
                    rm.MAX_ENVELOPE_BYTES,
                    allowed_hosts=GITHUB_ALLOWED_ASSET_HOSTS,
                    deadline=deadline,
                ),
                None,
            )
        except Exception as exc:
            return None, str(exc)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    f_gh = pool.submit(_fetch_one, gh_url, is_thunk=False)
    f_th = pool.submit(_fetch_one, thunk_url, is_thunk=True)
    try:
        remaining = max(0.0, deadline - time.monotonic())
        concurrent.futures.wait((f_gh, f_th), timeout=remaining)
    finally:
        pool.shutdown(wait=False)

    gh_raw, gh_err = f_gh.result() if f_gh.done() else (None, f"timed out fetching {gh_url}")
    th_raw, th_err = f_th.result() if f_th.done() else (None, f"timed out fetching {thunk_url}")

    # Verify both envelopes serially on the calling thread (never run pure-Python
    # ML-DSA-65 verification concurrently across threads).
    def _verify_one(raw: Optional[bytes], fetch_err: Optional[str]) -> Tuple[Optional[Any], Optional[str]]:
        if raw is None:
            return None, fetch_err or "unavailable"
        try:
            ver = rm.verify_release_envelope(
                raw,
                host=host,
                trusted_keys=start_keys,
                known_transition_digests=known_td,
            )
            return ver, None
        except Exception as exc:
            return None, str(exc)

    gh_ver, gh_err = _verify_one(gh_raw, gh_err)
    th_ver, th_err = _verify_one(th_raw, th_err)

    def _meta(ver: Optional[Any], err: Optional[str], url: str) -> Dict[str, Any]:
        if ver is None:
            return {"url": url, "verified": False, "error": err or "unavailable"}
        return {
            "url": url,
            "verified": True,
            "release_sequence": ver.release_sequence,
            "version": ver.host_entry.version,
            "manifest_sha256": ver.manifest_sha256,
            "key_epoch": ver.key_epoch,
            "bootstrap_generation": ver.bootstrap_generation,
        }

    comp: Dict[str, Any] = {
        "github": _meta(gh_ver, gh_err, gh_url),
        "thunk_org": _meta(th_ver, th_err, thunk_url),
        "install_url": rm.PRODUCTION_THUNK_INSTALL_URL,
    }
    remote_part: Dict[str, Any] = {"checked_at": _now_iso(), "comparison": comp}

    if gh_ver is None or th_ver is None:
        sole = gh_ver if gh_ver is not None else th_ver
        sole_label = "GitHub" if gh_ver is not None else "thunk.org"
        missing = []
        if gh_ver is None:
            missing.append(f"GitHub ({gh_err})")
        if th_ver is None:
            missing.append(f"thunk.org ({th_err})")
        comp["status"] = "incomplete"
        comp["message"] = f"Comparison incomplete: could not verify {'; '.join(missing)}."
        remote_part["verified"] = False
        remote_part["latest_version"] = None
        remote_part["check_error"] = comp["message"]
        if sole is not None:
            # Persist a sole authenticated newer observation even during peer outage
            # so a withholding mirror cannot evade rollback protection via errors.
            try:
                ts.observe_verified_release(tpath, sole, installed_version=installed_version, env=environ)
                remote_part["observed_version"] = sole.host_entry.version
                remote_part["observed_release_sequence"] = sole.release_sequence
                remote_part["observed_source"] = sole_label
                remote_part["release_sequence"] = sole.release_sequence
                remote_part["manifest_sha256"] = sole.manifest_sha256
            except ts.TrustRollbackError:
                cur_rec = ts.read_trust_record(tpath, host=host, env=environ)
                comp["message"] += (
                    f" {sole_label} serves older authenticated release {sole.release_sequence}"
                    + (
                        f" (behind previously verified release {cur_rec.highest_release_sequence})."
                        if cur_rec is not None
                        else "."
                    )
                )
                remote_part["check_error"] = comp["message"]
            except ts.TrustConflictError as exc:
                comp["status"] = "conflict"
                comp["message"] = f"Trust history rejected {sole_label} release {sole.release_sequence}: {exc}"
                remote_part["check_error"] = comp["message"]
            except ts.TrustStateError as exc:
                comp["status"] = "error"
                comp["message"] = f"Trust state storage error while recording {sole_label} release {sole.release_sequence}: {exc}"
                remote_part["check_error"] = comp["message"]
        return remote_part

    # Compare authenticated transition_digests at shared epochs BEFORE ranking sequences.
    gh_td = dict(getattr(gh_ver, "transition_digests", ()))
    th_td = dict(getattr(th_ver, "transition_digests", ()))
    for ep in sorted(set(gh_td.keys()) & set(th_td.keys())):
        if gh_td[ep] != th_td[ep]:
            reason = (
                f"GitHub and thunk.org present conflicting key-transition chains for epoch {ep} "
                f"(GitHub seq {gh_ver.release_sequence}, thunk.org seq {th_ver.release_sequence})."
            )
            ts.record_conflict(
                tpath,
                host=host,
                kind="key_fork",
                reason=reason,
                sequence=max(gh_ver.release_sequence, th_ver.release_sequence),
                bootstrap_generation=gh_ver.bootstrap_generation,
                key_epoch=start_keys.key_epoch,
                active_keys=start_keys,
                env=environ,
            )
            comp["status"] = "conflict"
            comp["message"] = reason
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = reason
            return remote_part

    if gh_ver.release_sequence == th_ver.release_sequence:
        if gh_ver.manifest_sha256 != th_ver.manifest_sha256:
            reason = (
                f"GitHub and thunk.org serve different signed manifests for release sequence "
                f"{gh_ver.release_sequence} (GitHub {gh_ver.manifest_sha256[:12]}, thunk.org {th_ver.manifest_sha256[:12]})."
            )
            ts.record_conflict(
                tpath,
                host=host,
                kind="manifest_collision",
                reason=reason,
                sequence=gh_ver.release_sequence,
                bootstrap_generation=gh_ver.bootstrap_generation,
                key_epoch=gh_ver.key_epoch,
                active_keys=gh_ver.active_keys,
                env=environ,
            )
            comp["status"] = "conflict"
            comp["message"] = reason
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = reason
            return remote_part
        try:
            ts.observe_verified_release(tpath, gh_ver, installed_version=installed_version, env=environ)
        except ts.TrustRollbackError as exc:
            comp["status"] = "github_behind"
            comp["message"] = (
                f"Both sites serve authenticated release {gh_ver.release_sequence}, "
                f"which is behind previously verified history ({exc})."
            )
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        except ts.TrustConflictError as exc:
            comp["status"] = "conflict"
            comp["message"] = f"Trust history rejected release {gh_ver.release_sequence}: {exc}"
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        except ts.TrustStateError as exc:
            comp["status"] = "error"
            comp["message"] = f"Trust state storage error for release {gh_ver.release_sequence}: {exc}"
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        comp["status"] = "match"
        comp["message"] = (
            f"GitHub and thunk.org match on signed release {gh_ver.release_sequence} "
            f"({gh_ver.host_entry.version})."
        )
        remote_part.update(
            {
                "verified": True,
                "latest_version": gh_ver.host_entry.version,
                "release_sequence": gh_ver.release_sequence,
                "manifest_sha256": gh_ver.manifest_sha256,
                "bootstrap_generation": gh_ver.bootstrap_generation,
                "key_epoch": gh_ver.key_epoch,
                "archive_filename": gh_ver.host_entry.archive_filename,
                "archive_sha256": gh_ver.host_entry.archive_sha256,
            }
        )
        return remote_part

    if th_ver.release_sequence > gh_ver.release_sequence:
        try:
            ts.observe_verified_release(tpath, th_ver, installed_version=installed_version, env=environ)
        except ts.TrustRollbackError as exc:
            comp["status"] = "github_behind"
            comp["message"] = (
                f"GitHub ({gh_ver.release_sequence}) and thunk.org ({th_ver.release_sequence}) "
                f"are behind previously verified history ({exc})."
            )
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        except ts.TrustConflictError as exc:
            comp["status"] = "conflict"
            comp["message"] = f"Trust history rejected thunk.org release {th_ver.release_sequence}: {exc}"
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        except ts.TrustStateError as exc:
            comp["status"] = "error"
            comp["message"] = f"Trust state storage error for thunk.org release {th_ver.release_sequence}: {exc}"
            remote_part["verified"] = False
            remote_part["latest_version"] = None
            remote_part["check_error"] = comp["message"]
            return remote_part
        comp["status"] = "github_behind"
        comp["message"] = (
            f"thunk.org has signed release {th_ver.release_sequence} ({th_ver.host_entry.version}), "
            f"while GitHub still serves release {gh_ver.release_sequence} ({gh_ver.host_entry.version}). "
            f"Wait for GitHub to catch up or download manually from {rm.PRODUCTION_THUNK_INSTALL_URL}."
        )
        remote_part.update(
            {
                "verified": True,
                "latest_version": th_ver.host_entry.version,
                "release_sequence": th_ver.release_sequence,
                "manifest_sha256": th_ver.manifest_sha256,
                "check_error": comp["message"],
            }
        )
        return remote_part

    # GitHub is ahead of thunk.org: retain the newer authenticated GitHub record.
    try:
        ts.observe_verified_release(tpath, gh_ver, installed_version=installed_version, env=environ)
    except ts.TrustRollbackError as exc:
        comp["status"] = "github_behind"
        comp["message"] = (
            f"GitHub release {gh_ver.release_sequence} is behind previously verified history ({exc})."
        )
        remote_part["verified"] = False
        remote_part["latest_version"] = None
        remote_part["check_error"] = comp["message"]
        return remote_part
    except ts.TrustConflictError as exc:
        comp["status"] = "conflict"
        comp["message"] = f"Trust history rejected GitHub release {gh_ver.release_sequence}: {exc}"
        remote_part["verified"] = False
        remote_part["latest_version"] = None
        remote_part["check_error"] = comp["message"]
        return remote_part
    except ts.TrustStateError as exc:
        comp["status"] = "error"
        comp["message"] = f"Trust state storage error for GitHub release {gh_ver.release_sequence}: {exc}"
        remote_part["verified"] = False
        remote_part["latest_version"] = None
        remote_part["check_error"] = comp["message"]
        return remote_part
    comp["status"] = "thunk_behind"
    comp["message"] = (
        f"GitHub is ahead of thunk.org: GitHub has signed release {gh_ver.release_sequence} "
        f"({gh_ver.host_entry.version}), while thunk.org shows release {th_ver.release_sequence} "
        f"({th_ver.host_entry.version}). This may reflect normal publication delay."
    )
    remote_part.update(
        {
            "verified": True,
            "latest_version": gh_ver.host_entry.version,
            "release_sequence": gh_ver.release_sequence,
            "manifest_sha256": gh_ver.manifest_sha256,
            "bootstrap_generation": gh_ver.bootstrap_generation,
            "key_epoch": gh_ver.key_epoch,
            "archive_filename": gh_ver.host_entry.archive_filename,
            "archive_sha256": gh_ver.host_entry.archive_sha256,
        }
    )
    return remote_part


def check_for_update(
    host: str,
    plugin_root: Path,
    force: bool = False,
    env: Optional[Mapping[str, str]] = None,
    fetch: Optional[Fetcher] = None,
    runner: Optional[Runner] = None,
    running_version: Optional[str] = None,
    compare_thunk: bool = False,
) -> Dict[str, Any]:
    """Compare the installed version with the latest dual-signed release on GitHub."""
    environ = _env(env)
    cfg = _host_config(host)
    root = Path(plugin_root).resolve()
    try:
        repo, ref = update_source(host, environ)
    except ValueError as exc:
        repo = cfg["repo"]
        ref = DEFAULT_REF
        source_error: Optional[str] = str(exc)
    else:
        source_error = None
    sdir = state_dir(host, environ)
    cache_key = f"{host}|{sdir}|{root}|{repo}|{ref}"
    result: Dict[str, Any] = {
        "host": host,
        "repo": repo,
        "ref": ref,
        "repo_url": f"https://github.com/{repo}",
        "plugin_root": str(root),
        # Even with TOKEN_USAGE_UPDATE_REPO or _REF set, production public-key
        # signatures are still strictly required; source_overridden only prompts
        # the user to confirm the alternate download mirror.
        "source_overridden": (repo.lower(), ref) != (cfg["repo"].lower(), DEFAULT_REF),
    }
    if running_version:
        result["running_version"] = running_version

    # Fast local-only poll while an update helper is actively running: zero CLI
    # subprocesses and zero network I/O, tolerating a temporarily missing plugin.json.
    early_status = read_status(host, environ)
    if not force and not compare_thunk and early_status and early_status.get("state") == "running":
        try:
            inst_ver = read_local_manifest(host, root).get("version")
        except (OSError, ValueError):
            inst_ver = early_status.get("from_version") or running_version
        result["installed_version"] = inst_ver
        result["latest_version"] = early_status.get("to_version")
        result["update_available"] = False
        result["ahead_of_signed_release"] = False
        result["can_update"] = False
        result["cannot_update_reason"] = "An update is already running."
        result["last_update"] = early_status
        result["update_running"] = True
        result["restart_required"] = False
        dismissed_until = reminder_dismissed_until(host, environ)
        result["reminder_dismissed_until"] = dismissed_until
        result["reminder_suppressed"] = dismissed_until is not None
        return result

    try:
        local = read_local_manifest(host, root)
        result["installed_version"] = local.get("version")
    except (OSError, ValueError) as exc:
        result["installed_version"] = None
        result["error"] = f"Could not read the installed manifest: {exc}"

    if source_error:
        _check_cache.pop(cache_key, None)
        remote_part: Dict[str, Any] = {
            "checked_at": _now_iso(),
            "latest_version": None,
            "check_error": source_error,
        }
    elif compare_thunk:
        _check_cache.pop(cache_key, None)
        try:
            remote_part = _compare_with_thunk(
                host=host,
                repo=repo,
                installed_version=result.get("installed_version"),
                environ=environ,
                fetch=fetch,
            )
            if "check_error" not in remote_part and (remote_part.get("comparison") or {}).get("status") in ("match", "thunk_behind"):
                _check_cache[cache_key] = (time.monotonic(), remote_part)
        except Exception as exc:
            remote_part = {
                "checked_at": _now_iso(),
                "latest_version": None,
                "verified": False,
                "check_error": f"Comparison failed: {exc}",
                "comparison": {"status": "incomplete", "message": f"Comparison failed: {exc}"},
            }
    else:
        cached = _check_cache.get(cache_key)
        cache_valid = False
        cache_trust_error: Optional[str] = None
        if not force and cached is not None and time.monotonic() - cached[0] < CHECK_CACHE_TTL_SECONDS:
            cand = cached[1]
            try:
                ts = _load_local_module("trust_state")
                on_disk = ts.read_trust_record(trust_state_path(host, environ), host=host, env=environ)
            except Exception as exc:
                _check_cache.pop(cache_key, None)
                cache_trust_error = f"Could not validate cached update check against release-trust.json: {exc}"
                on_disk = None
            else:
                # Fail closed when release-trust.json has a persisted conflict or diverged.
                if on_disk is None:
                    cache_valid = True
                elif (
                    on_disk.conflict is None
                    and cand.get("bootstrap_generation") == on_disk.bootstrap_generation
                    and cand.get("key_epoch") == on_disk.current_key_epoch
                    and cand.get("release_sequence") == on_disk.highest_release_sequence
                    and cand.get("manifest_sha256") == on_disk.manifest_sha256
                ):
                    cache_valid = True
                else:
                    _check_cache.pop(cache_key, None)
        if cache_trust_error is not None:
            remote_part = {
                "checked_at": _now_iso(),
                "latest_version": None,
                "verified": False,
                "check_error": cache_trust_error,
            }
        elif cache_valid and cached is not None:
            remote_part = dict(cached[1])
        else:
            remote_part = {"checked_at": _now_iso()}
            url = release_envelope_url(repo)
            try:
                rm = _load_local_module("release_manifest")
                ts = _load_local_module("trust_state")
                pinned = rm.production_trusted_keys()
                tpath = trust_state_path(host, environ)
                # Offline recovery enrollment for higher baked bootstrap_generation.
                ts.enroll_bootstrap_generation(tpath, pinned, host=host, env=environ)
                existing_rec = ts.read_trust_record(tpath, host=host, env=environ)
                start_keys, known_td = ts.resolve_starting_keys(pinned, existing_rec)
                if fetch is not None:
                    raw = fetch(url, rm.MAX_ENVELOPE_BYTES)
                else:
                    slot_status, slot_val, slot_err = _run_in_foreground_slot(
                        lambda: _fetch_https_only(
                            url,
                            rm.MAX_ENVELOPE_BYTES,
                            timeout=CHECK_HTTP_TIMEOUT_SECONDS,
                            allowed_hosts=GITHUB_ALLOWED_ASSET_HOSTS,
                        ),
                        timeout=CHECK_HTTP_TIMEOUT_SECONDS,
                    )
                    if slot_status == "busy":
                        remote_part["check_error"] = (
                            "A previous update check is still finishing; please retry shortly."
                        )
                        raise UpdateLockBusyError("foreground check slot busy")
                    if slot_status == "timeout":
                        raise TimeoutError(f"timed out fetching {url} after {CHECK_HTTP_TIMEOUT_SECONDS}s")
                    if slot_status == "error":
                        raise slot_err if slot_err is not None else RuntimeError("fetch failed")
                    raw = slot_val
                verified = rm.verify_release_envelope(
                    raw,
                    host=host,
                    trusted_keys=start_keys,
                    known_transition_digests=known_td,
                )
                ts.observe_verified_release(
                    tpath,
                    verified,
                    installed_version=result.get("installed_version"),
                    env=environ,
                )
                entry = verified.host_entry
                remote_part.update(
                    {
                        "latest_version": entry.version,
                        "release_sequence": verified.release_sequence,
                        "manifest_sha256": verified.manifest_sha256,
                        "bootstrap_generation": verified.bootstrap_generation,
                        "key_epoch": verified.key_epoch,
                        "archive_filename": entry.archive_filename,
                        "archive_sha256": entry.archive_sha256,
                        "verified": True,
                    }
                )
            except UpdateLockBusyError:
                remote_part["latest_version"] = None
                remote_part["verified"] = False
                remote_part["busy"] = True
                if "check_error" not in remote_part:
                    remote_part["check_error"] = "Another update or trust check is busy; please retry shortly."
            except Exception as exc:
                remote_part["latest_version"] = None
                remote_part["verified"] = False
                # Map authenticated rollback (lagging mirror) distinctly from verification failures.
                ts_mod = sys.modules.get("trust_state")
                if ts_mod is not None and isinstance(exc, getattr(ts_mod, "TrustRollbackError", ())):
                    remote_part["github_behind"] = True
                    remote_part["check_error"] = (
                        f"GitHub serves an older authenticated release that is behind previously verified history: {exc}"
                    )
                else:
                    remote_part["check_error"] = f"Could not verify signed release from {url}: {exc}"
            if "check_error" not in remote_part:
                _check_cache[cache_key] = (time.monotonic(), remote_part)
            else:
                _check_cache.pop(cache_key, None)
    result.update(remote_part)

    installed_v = parse_version(result.get("installed_version"))
    latest_v = parse_version(result.get("latest_version"))
    running_v = parse_version(running_version) if running_version else None
    comp_status = (result.get("comparison") or {}).get("status") if isinstance(result.get("comparison"), dict) else None
    blocked_by_comparison = comp_status in ("conflict", "github_behind", "incomplete")
    result["ahead_of_signed_release"] = bool(installed_v and latest_v and installed_v > latest_v and not blocked_by_comparison)
    result["update_available"] = bool(installed_v and latest_v and latest_v > installed_v and not blocked_by_comparison)

    if self_update_disabled(environ):
        result["can_update"] = False
        result["cannot_update_reason"] = self_update_disabled_reason(environ)
    elif comp_status in ("conflict", "github_behind"):
        result["can_update"] = False
        result["cannot_update_reason"] = str((result.get("comparison") or {}).get("message") or "Update blocked by comparison.")
    else:
        mg_key = f"{host}|{sdir}|{root}"
        mg_cached = _managed_cache.get(mg_key)
        if not force and runner is None and mg_cached is not None and time.monotonic() - mg_cached[0] < MANAGED_CACHE_TTL_SECONDS:
            ok, reason, _details = mg_cached[1]
        else:
            ok, reason, _details = managed_install(host, root, environ, runner=runner)
            if runner is None:
                _managed_cache[mg_key] = (time.monotonic(), (ok, reason, _details))
        result["can_update"] = ok
        if not ok:
            result["cannot_update_reason"] = reason

    last = read_status(host, environ)
    if last:
        result["last_update"] = last
    result["update_running"] = bool(last and last.get("state") == "running")
    restart_needed = bool(running_v and installed_v and installed_v > running_v)
    if not restart_needed and last and last.get("state") == "succeeded" and last.get("restart_required"):
        to_v = parse_version(last.get("to_version"))
        if running_v is None or (to_v is not None and to_v > running_v):
            restart_needed = True
    result["restart_required"] = restart_needed
    dismissed_until = reminder_dismissed_until(host, environ)
    result["reminder_dismissed_until"] = dismissed_until
    result["reminder_suppressed"] = dismissed_until is not None
    return result


# ---------------------------------------------------------------------------
# Starting an update
# ---------------------------------------------------------------------------


def start_update(
    host: str,
    plugin_root: Path,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Runner] = None,
    popen: Optional[Callable[..., Any]] = None,
    expected_manifest_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """Launch the detached verified update helper. Returns immediately with zero network I/O."""
    environ = _env(env)
    cfg = _host_config(host)
    root = Path(plugin_root).resolve()
    if self_update_disabled(environ):
        return {"started": False, "error": self_update_disabled_reason(environ)}

    if expected_manifest_sha256 is not None:
        if not isinstance(expected_manifest_sha256, str) or not _HEX64_RE.fullmatch(expected_manifest_sha256):
            return {"started": False, "error": "expected_manifest_sha256 must be a 64-character lowercase hex SHA-256."}

    try:
        repo, ref = update_source(host, environ)
    except ValueError as exc:
        return {"started": False, "error": str(exc)}

    # Only bind to an explicit expected_manifest_sha256 supplied by the caller;
    # never implicitly bind updates to unseen in-memory cached digests.
    bound_digest = expected_manifest_sha256

    sdir = state_dir(host, environ)
    try:
        return _start_update_locked(
            host=host,
            cfg=cfg,
            root=root,
            environ=environ,
            sdir=sdir,
            repo=repo,
            ref=ref,
            bound_digest=bound_digest,
            runner=runner,
            popen=popen,
        )
    except UpdateLockBusyError:
        return {
            "started": False,
            "busy": True,
            "error": "Another update or trust operation is currently busy; please retry shortly.",
        }


def _helper_work_parent(host: str, environ: Mapping[str, str], sdir: Path) -> Path:
    """Return a workspace parent directory outside any subtree the host may delete.

    For Claude Code, removing a marketplace can delete ``CLAUDE_PLUGIN_DATA``,
    so helper workspaces and rollback copies must live outside that subtree.
    """
    if host == "claude":
        cfg_dir = _validated_dir_path(_env_str(environ, "CLAUDE_CONFIG_DIR"), environ) or (_home(environ) / ".claude")
        data_root = _claude_data_dir(environ)
        try:
            sdir_res = sdir.resolve()
            data_res = data_root.resolve()
            if sdir_res == data_res or data_res in sdir_res.parents:
                alt = cfg_dir / "plugins" / ".token-usage-update-work"
                alt.mkdir(parents=True, exist_ok=True)
                if hasattr(os, "chmod") and hasattr(os, "getuid"):
                    os.chmod(alt, 0o700)
                return alt
        except OSError:
            pass
    return sdir


def _claude_data_dir(environ: Mapping[str, str]) -> Path:
    explicit = _validated_dir_path(_env_str(environ, "CLAUDE_PLUGIN_DATA"), environ)
    if explicit is not None:
        return explicit
    cfg_dir = _validated_dir_path(_env_str(environ, "CLAUDE_CONFIG_DIR"), environ) or (_home(environ) / ".claude")
    return cfg_dir / "plugins" / "data" / "token-usage-teds-token-usage"


def _is_sqlite_filename(name: str) -> bool:
    low = name.lower()
    return low.endswith((".sqlite", ".sqlite3", ".db"))


def _snapshot_sqlite_file(src: Path, dst: Path) -> None:
    """Take a consistent online backup of a SQLite database."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    encoded = urllib.parse.quote(str(src.resolve()), safe="/:")
    src_uri = f"file:{encoded}?mode=ro"
    src_conn = sqlite3.connect(src_uri, uri=True, timeout=10.0)
    try:
        dst_conn = sqlite3.connect(str(dst), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _snapshot_user_data(data_dir: Path, backup_dir: Path) -> List[str]:
    """Snapshot private user data (with consistent SQLite backups) outside host-deletable dirs.

    Skips transient lock/temp files and never treats ``release-trust.json`` as
    rollbackable state. Returns the list of captured relative paths.
    """
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    if not data_dir.is_dir():
        return []
    backup_dir.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "chmod") and hasattr(os, "getuid"):
        os.chmod(backup_dir, 0o700)

    captured: List[str] = []
    sqlite_rels = set()
    for cur, dirs, files in os.walk(data_dir):
        cur_p = Path(cur)
        rel_dir = cur_p.relative_to(data_dir)
        dirs[:] = sorted(
            d for d in dirs
            if not (rel_dir == Path(".") and d == "update")
            and not d.startswith("update-")
        )
        for fname in sorted(files):
            if fname.endswith(("-wal", "-shm", "-journal")):
                continue
            rel = rel_dir / fname if rel_dir != Path(".") else Path(fname)
            src = cur_p / fname
            if src.is_symlink() or not src.is_file():
                continue
            if rel.name == "release-trust.json" or rel.name == ".update.lock":
                continue
            dst = backup_dir / rel
            if _is_sqlite_filename(fname):
                # Validate sqlite header before using sqlite3.backup so plain-text test
                # fixtures or non-DB files named .sqlite3 are still safely copied as bytes.
                try:
                    with open(src, "rb") as fh:
                        header = fh.read(16)
                except OSError as exc:
                    raise UpdateError(f"Could not read user data file {src} for backup: {exc}") from None
                if header == b"SQLite format 3\x00":
                    try:
                        _snapshot_sqlite_file(src, dst)
                    except (sqlite3.Error, OSError) as exc:
                        raise UpdateError(f"Could not snapshot SQLite database {src}: {exc}") from None
                    sqlite_rels.add(rel.as_posix())
                    captured.append(rel.as_posix())
                    continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dst)
            except OSError as exc:
                raise UpdateError(f"Could not copy user data file {src} for backup: {exc}") from None
            captured.append(rel.as_posix())

    # Also capture update/status.json and update/update.log if present, never release-trust.json.
    return captured


def _verify_user_data_present(backup_dir: Path, data_dir: Path, captured: Sequence[str]) -> Tuple[bool, str]:
    if not captured:
        return True, ""
    if not data_dir.is_dir():
        return False, f"User data directory {data_dir} is missing."
    for rel_s in captured:
        target = data_dir / rel_s
        if not target.is_file():
            return False, f"User data file {target} is missing."
    return True, ""


def _restore_user_data_if_needed(backup_dir: Path, data_dir: Path, captured: Sequence[str]) -> Tuple[bool, str]:
    """Restore missing private user data from backup without ever overwriting trust state."""
    if not captured or not backup_dir.is_dir():
        return True, ""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        for rel_s in captured:
            if Path(rel_s).name == "release-trust.json":
                continue
            src = backup_dir / rel_s
            dst = data_dir / rel_s
            if not src.is_file() or dst.is_file():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if _is_sqlite_filename(dst.name):
                try:
                    with open(dst, "rb") as fh:
                        header = fh.read(16)
                    if header == b"SQLite format 3\x00":
                        conn = sqlite3.connect(str(dst), timeout=5.0)
                        try:
                            row = conn.execute("PRAGMA quick_check").fetchone()
                            if not row or row[0] != "ok":
                                return False, f"Restored SQLite database {dst} failed quick_check: {row!r}"
                        finally:
                            conn.close()
                except (sqlite3.Error, OSError) as exc:
                    return False, f"Could not verify restored SQLite database {dst}: {exc}"
    except OSError as exc:
        return False, f"Could not restore user data into {data_dir}: {exc}"
    return _verify_user_data_present(backup_dir, data_dir, captured)


def _format_observed_state(inv: Mapping[str, Any]) -> str:
    if not inv.get("ok"):
        return f"registration state unknown ({inv.get('error') or 'list failed'})"
    entries = inv.get("plugin_entries") or []
    if not entries:
        return "no token-usage registration reported"
    parts = []
    for e in entries:
        ident = e.get("id") or e.get("pluginId") or e.get("name") or PLUGIN_NAME
        ver = e.get("version") or "unknown"
        scope = e.get("scope")
        parts.append(f"{ident} {ver}" + (f" [scope={scope}]" if scope else ""))
    return "observed: " + ", ".join(parts)


def _start_update_locked(
    *,
    host: str,
    cfg: Mapping[str, Any],
    root: Path,
    environ: Mapping[str, str],
    sdir: Path,
    repo: str,
    ref: str,
    bound_digest: Optional[str],
    runner: Optional[Runner],
    popen: Optional[Callable[..., Any]],
) -> Dict[str, Any]:
    # Fast lock check first (zero CLI subprocess while another update/trust op holds the lock).
    with _start_lock(sdir, timeout=1.0):
        last = read_status(host, environ)
        if last and last.get("state") == "running":
            return {"started": False, "error": "An update is already running.", "status": last}

    # Run the CLI preflight outside _start_lock so slow host CLIs never stall
    # lock holders; the detached helper re-runs authoritative checks under lock.
    ok, reason, details = managed_install(host, root, environ, runner=runner)
    if not ok:
        return {"started": False, "error": reason}

    with _start_lock(sdir, timeout=1.0):
        last = read_status(host, environ)
        if last and last.get("state") == "running":
            return {"started": False, "error": "An update is already running.", "status": last}

        spath = sdir / "status.json"
        log_path = sdir / "update.log"
        _rotate_log_if_needed(log_path)
        work_parent = _helper_work_parent(host, environ, sdir)
        work_dir = Path(tempfile.mkdtemp(prefix="update-", dir=str(work_parent)))

        # Stage a private copy of self_update and all trusted verifiers so the
        # helper runs under python -I independently of the replaced plugin dir.
        try:
            helper = _stage_helper_workspace(work_dir)
        except (UpdateError, OSError) as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            return {"started": False, "error": f"Could not stage trusted update verifiers: {exc}"}

        try:
            installed_version = read_local_manifest(host, root).get("version")
        except (OSError, ValueError):
            installed_version = None

        initial_status: Dict[str, Any] = {
            "state": "running",
            "stage": "starting",
            "host": host,
            "repo": repo,
            "ref": ref,
            "from_version": installed_version,
            "started_at": _now_iso(),
            "started_epoch": time.time(),
            "pid": None,
            "message": "Starting verified update...",
            "log": str(log_path),
        }
        if bound_digest:
            initial_status["expected_manifest_sha256"] = bound_digest
        _write_status(spath, initial_status)

        cmd = [
            sys.executable or "python3",
            "-I",
            "-B",
            str(helper),
            "--run-helper",
            "--host", host,
            "--plugin-root", str(root),
            "--cli", str(details.get("cli")),
            "--plugin-id", str(details.get("plugin_id") or PLUGIN_NAME),
            "--repo", repo,
            "--ref", ref,
            "--work-dir", str(work_dir),
            "--status-file", str(spath),
        ]
        if bound_digest:
            cmd += ["--expected-manifest-sha256", bound_digest]
        if host == "claude":
            cmd += ["--cli-cwd", os.getcwd()]
        if details.get("marketplace"):
            cmd += ["--marketplace", str(details["marketplace"])]
        if details.get("scope"):
            cmd += ["--scope", str(details["scope"])]

        child_env = {k: v for k, v in environ.items() if not k.startswith("_TOKEN_USAGE_")}
        log_fh = open(log_path, "a", encoding="utf-8")  # noqa: SIM115 - handed to the child
        try:
            log_fh.write(f"\n=== {_now_iso()} update {host} from {repo}@{ref} ===\n")
            log_fh.flush()
            kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
                "env": child_env,
                "cwd": str(work_dir if host == "claude" else sdir),
                "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            else:
                kwargs["start_new_session"] = True
            proc = (popen or subprocess.Popen)(cmd, **kwargs)
        except OSError as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            _write_status(
                spath,
                {
                    "state": "failed",
                    "stage": "starting",
                    "host": host,
                    "message": f"Could not start the update helper: {exc}",
                    "finished_at": _now_iso(),
                },
            )
            return {"started": False, "error": f"Could not start the update helper: {exc}"}
        finally:
            log_fh.close()

        child_pid = getattr(proc, "pid", None)
        status = read_status(host, environ) or dict(initial_status)
        if status.get("state") == "running" and status.get("pid") is None and isinstance(child_pid, int):
            status["pid"] = child_pid
            _write_status(spath, status)

    return {
        "started": True,
        "status": status,
        "status_file": str(spath),
        "log": str(log_path),
        "message": f"Update started. {cfg['restart_hint']}",
    }


# ---------------------------------------------------------------------------
# The detached helper
# ---------------------------------------------------------------------------


class UpdateError(Exception):
    pass


def _open_local(req: urllib.request.Request, timeout: int) -> Any:
    """Open a request to this machine, never through a configured proxy."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)


def _is_loopback_address(address: str) -> bool:
    """Return True for exactly host:port, where host is this machine."""
    try:
        parts = urllib.parse.urlsplit(f"http://{address}")
        port = parts.port
    except ValueError:
        return False
    return (
        parts.netloc == address
        and "@" not in address
        and parts.hostname in ("localhost", "127.0.0.1", "::1")
        and bool(port)
    )


def safe_extract_zip(
    archive: bytes,
    dest: Path,
    *,
    max_bytes: int = MAX_EXTRACTED_BYTES,
    max_files: int = MAX_EXTRACTED_FILES,
) -> Path:
    """Extract a verified .zip archive safely with streaming byte-bounded reads.

    Counts actual decompressed bytes rather than trusting ZipInfo.file_size,
    restores normalized 0644/0755 POSIX modes, and rejects symlinks, special
    file types/bits, path traversal, and duplicate or NFC case-folded
    colliding paths.
    """
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    tops = set()
    seen_paths: Dict[str, str] = {}
    total_bytes = 0

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(archive), "r")
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"Archive is not a valid ZIP file: {exc}") from None

    with zf_ctx as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise UpdateError(f"Archive has more than {max_files} entries")
        for info in infos:
            name = info.filename
            if not name or "\x00" in name or "\\" in name or name.startswith("/"):
                raise UpdateError(f"Refusing unsafe path in archive: {name!r}")
            norm_rel = name.rstrip("/")
            if not norm_rel:
                raise UpdateError(f"Refusing empty path in archive: {name!r}")
            parts = norm_rel.split("/")
            if any(p in ("", ".", "..") or ":" in p for p in parts):
                raise UpdateError(f"Refusing unsafe path in archive: {name!r}")

            folded = unicodedata.normalize("NFC", norm_rel).casefold()
            if folded in seen_paths:
                raise UpdateError(
                    f"Refusing duplicate or case-colliding path in archive: {seen_paths[folded]!r} vs {norm_rel!r}"
                )
            seen_paths[folded] = norm_rel
            tops.add(parts[0])

            unix_mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)
            if file_type == stat.S_IFLNK:
                raise UpdateError(f"Refusing symlink in archive: {name!r}")
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise UpdateError(f"Refusing special file in archive: {name!r}")
            if (unix_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)) != 0:
                raise UpdateError(f"Refusing special permission bits in archive: {name!r}")

            target = (dest / norm_rel).resolve()
            if dest != target and dest not in target.parents:
                raise UpdateError(f"Refusing path outside destination: {name!r}")

            if info.is_dir() or file_type == stat.S_IFDIR:
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info, "r") as src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise UpdateError(f"Archive expands to more than {max_bytes} bytes")
                        out.write(chunk)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
                raise UpdateError(f"Damaged or unsupported ZIP entry {name!r}: {exc}") from None

            is_exec = bool(unix_mode & 0o111)
            os.chmod(target, 0o755 if is_exec else 0o644)

    if len(tops) != 1:
        raise UpdateError(f"Expected one top-level directory in archive, found {sorted(tops)}")
    return dest / tops.pop()


class _Helper:
    def __init__(self, args: argparse.Namespace, fetch: Optional[Fetcher] = None, runner: Optional[Runner] = None):
        self.args = args
        self.status_file = Path(args.status_file)
        self.fetch = fetch or (
            lambda url, max_bytes: _fetch_https_only(
                url,
                max_bytes,
                timeout=ARCHIVE_HTTP_TIMEOUT_SECONDS if max_bytes >= MAX_ARCHIVE_BYTES else HTTP_TIMEOUT_SECONDS,
                per_socket_timeout=(
                    ARCHIVE_PER_SOCKET_TIMEOUT_SECONDS
                    if max_bytes >= MAX_ARCHIVE_BYTES
                    else HTTP_PER_SOCKET_TIMEOUT_SECONDS
                ),
                allowed_hosts=GITHUB_ALLOWED_ASSET_HOSTS,
            )
        )
        self.runner = runner or subprocess.run
        try:
            self.status: Dict[str, Any] = json.loads(self.status_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.status = {}
        self.status.update({"state": "running", "pid": os.getpid(), "host": args.host})

    def _safe_stage(self, stage: str, message: str) -> Optional[str]:
        print(f"[{_now_iso()}] {stage}: {message}", flush=True)
        self.status.update({"stage": stage, "message": message})
        try:
            _write_status(self.status_file, self.status)
            return None
        except OSError as exc:
            err = f"status write failed during {stage}: {exc}"
            print(f"[{_now_iso()}] warning: {err}", flush=True)
            return err

    def _safe_finish(self, state: str, message: str, **extra: Any) -> Optional[str]:
        print(f"[{_now_iso()}] {state}: {message}", flush=True)
        self.status.update({"state": state, "message": message, "finished_at": _now_iso()}, **extra)
        try:
            _write_status(self.status_file, self.status)
            return None
        except OSError as exc:
            err = f"status write failed during {state}: {exc}"
            print(f"[{_now_iso()}] warning: {err}", flush=True)
            return err

    def stage(self, stage: str, message: str) -> None:
        print(f"[{_now_iso()}] {stage}: {message}", flush=True)
        self.status.update({"stage": stage, "message": message})
        _write_status(self.status_file, self.status)

    def finish(self, state: str, message: str, **extra: Any) -> None:
        print(f"[{_now_iso()}] {state}: {message}", flush=True)
        self.status.update({"state": state, "message": message, "finished_at": _now_iso()}, **extra)
        _write_status(self.status_file, self.status)

    def cli(self, *cli_args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        cmd = [self.args.cli, *cli_args]
        print("$ " + " ".join(cmd), flush=True)
        # Never default to the inherited working directory: for agy it is the
        # plugin directory, which `plugin uninstall` deletes.
        cwd = getattr(self.args, "cli_cwd", "") or self.args.work_dir
        try:
            proc = self.runner(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=COMMAND_TIMEOUT_SECONDS,
                cwd=cwd,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # Raise UpdateError so that a command that cannot even start
            # still triggers the agy rollback.
            raise UpdateError(f"`{' '.join(cmd[1:])}` could not be run: {exc}") from None
        if proc.stdout:
            print(proc.stdout.rstrip(), flush=True)
        if proc.stderr:
            print(proc.stderr.rstrip(), flush=True)
        if check and proc.returncode != 0:
            raise UpdateError(
                f"`{' '.join(cmd[1:])}` exited with status {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()[:400]}"
            )
        return proc

    def verify_and_stage_release(
        self,
        *,
        trusted_keys: Any,
        trust_path: Path,
        expected_manifest_sha256: Optional[str] = None,
        installed_version: Optional[str] = None,
        expected_channel: str = "stable",
    ) -> Tuple[Any, Path]:
        """Verify envelope signatures, transitions, rollback state, and .zip archive.

        Loads trusted verification modules from this helper's own private work
        directory, never from candidate code.
        """
        helper_dir = Path(__file__).resolve().parent
        # Ensure trust_state._load_self_update() reuses this isolated entry module
        # rather than re-importing self_update from disk under python -I.
        sys.modules.setdefault("self_update", sys.modules[__name__])
        rm = _load_local_module("release_manifest", helper_dir)
        ts = _load_local_module("trust_state", helper_dir)
        vendor_dir = helper_dir / "_vendor"

        self.stage("verifying", f"Fetching and verifying signed release from {self.args.repo}...")
        try:
            # Offline recovery enrollment before any network access.
            ts.enroll_bootstrap_generation(trust_path, trusted_keys, host=self.args.host, channel=expected_channel)
            existing_rec = ts.read_trust_record(trust_path, host=self.args.host, channel=expected_channel)
            start_keys, known_td = ts.resolve_starting_keys(trusted_keys, existing_rec)
        except (ts.TrustStateError, UpdateLockBusyError, OSError) as exc:
            raise UpdateError(str(exc)) from None

        env_url = release_envelope_url(self.args.repo)
        env_bytes = self.fetch(env_url, rm.MAX_ENVELOPE_BYTES)
        try:
            verified = rm.verify_release_envelope(
                env_bytes,
                host=self.args.host,
                trusted_keys=start_keys,
                expected_channel=expected_channel,
                known_transition_digests=known_td,
                vendor_dir=vendor_dir,
            )
        except Exception as exc:
            raise UpdateError(f"Release verification failed: {exc}") from None

        # Observe authenticated newer metadata BEFORE checking approval digest
        # so an approval mismatch still advances monotonic trust state before
        # halting for fresh user approval (and before downloading any ZIP).
        try:
            outcome = ts.observe_verified_release(
                trust_path,
                verified,
                installed_version=installed_version,
            )
        except (ts.TrustStateError, UpdateLockBusyError) as exc:
            raise UpdateError(str(exc)) from None

        if expected_manifest_sha256 and verified.manifest_sha256 != expected_manifest_sha256:
            raise UpdateError(
                "The published release changed after approval "
                f"(expected manifest {expected_manifest_sha256[:12]}, got {verified.manifest_sha256[:12]}). "
                "Check for updates again to review and approve the new release."
            )

        if installed_version is not None and not outcome.should_install:
            raise UpdateError(
                f"Verified release version {verified.host_entry.version!r} is not newer than "
                f"installed version {installed_version!r}."
            )

        entry = verified.host_entry
        self.stage("downloading", f"Downloading verified archive {entry.archive_filename}...")
        asset_url = release_asset_url(self.args.repo, entry.archive_filename, version=entry.version)
        archive_bytes = self.fetch(asset_url, MAX_ARCHIVE_BYTES)
        if len(archive_bytes) != entry.archive_size:
            raise UpdateError(
                f"Archive {entry.archive_filename} size mismatch: expected {entry.archive_size} bytes, got {len(archive_bytes)}"
            )
        actual_sha = hashlib.sha256(archive_bytes).hexdigest()
        if actual_sha != entry.archive_sha256:
            raise UpdateError(
                f"Archive {entry.archive_filename} SHA-256 mismatch: expected {entry.archive_sha256}, got {actual_sha}"
            )

        staged_root = safe_extract_zip(archive_bytes, Path(self.args.work_dir) / "new")
        staged_manifest = read_local_manifest(self.args.host, staged_root)
        if staged_manifest.get("name") != PLUGIN_NAME:
            raise UpdateError(f"Staged plugin is named {staged_manifest.get('name')!r}, not {PLUGIN_NAME!r}")
        if staged_manifest.get("version") != entry.version:
            raise UpdateError(
                f"Staged plugin version {staged_manifest.get('version')!r} does not match signed manifest version {entry.version!r}"
            )
        return verified, staged_root

    # -- Verified local installation adapters (private until Patch 10) -----

    def _query_inventory(
        self,
        host: str,
        env: Mapping[str, str],
        *,
        marketplace: str = SUPPORTED_MARKETPLACE,
        include_marketplaces: bool = False,
    ) -> Dict[str, Any]:
        return _query_host_inventory(
            host,
            env,
            lambda cmd_args: self.cli(*cmd_args, check=False),
            marketplace=marketplace,
            include_marketplaces=include_marketplaces,
        )

    def _recheck_before_activation_locked(
        self,
        verified: Any,
        *,
        host: str,
        installed_root: Path,
        env: Optional[Mapping[str, str]] = None,
        trust_path: Optional[Path] = None,
        marketplace: str = SUPPORTED_MARKETPLACE,
        scope: Optional[str] = None,
        include_marketplaces: bool = False,
    ) -> Dict[str, Any]:
        """Revalidate host inventory, installed version, and trust invariants under lock.

        Calls ``trust_state.observe_verified_release_locked()`` (no recursive
        locking) so concurrent trust advances, epoch retirements, registration
        changes, multi-scope ambiguities, or manual installs of a newer version
        abort cleanly before any host mutation.
        """
        environ = _env(env)
        installed_raw = read_local_manifest(host, installed_root).get("version")
        installed = parse_version(installed_raw)
        if installed is None:
            raise UpdateError(f"Could not read a valid installed version from {installed_root}.")
        new_version = verified.host_entry.version
        parsed_new = parse_version(new_version)
        if not parsed_new or parsed_new <= installed:
            raise UpdateError(
                f"Verified version {new_version!r} is not newer than the installed version {installed_raw!r}."
            )
        if trust_path is not None:
            helper_dir = Path(__file__).resolve().parent
            sys.modules.setdefault("self_update", sys.modules[__name__])
            ts = _load_local_module("trust_state", helper_dir)
            try:
                outcome = ts.observe_verified_release_locked(
                    trust_path,
                    verified,
                    installed_version=str(installed_raw),
                )
            except ts.TrustStateError as exc:
                raise UpdateError(str(exc)) from None
            if not outcome.should_install:
                raise UpdateError(
                    f"Verified release version {new_version!r} is not newer than installed version {installed_raw!r}."
                )

        inv = self._query_inventory(
            host,
            environ,
            marketplace=marketplace,
            include_marketplaces=include_marketplaces,
        )
        ok, reason, details = _resolve_active_registration(
            host,
            inv,
            installed_root,
            environ,
            marketplace=marketplace,
            scope=scope,
            cli_cwd=getattr(self.args, "cli_cwd", "") or None,
        )
        if not ok:
            raise UpdateError(reason)
        active_ver_raw = details.get("version")
        if active_ver_raw is not None:
            active_ver = parse_version(active_ver_raw)
            if active_ver is None:
                raise UpdateError(
                    f"Host reported an invalid active version {active_ver_raw!r} for {details.get('plugin_id') or PLUGIN_NAME}."
                )
            if active_ver >= parsed_new:
                raise UpdateError(
                    f"Verified version {new_version!r} is not newer than active registered version {active_ver_raw!r}."
                )
            if active_ver != installed:
                raise UpdateError(
                    f"Active registered version ({active_ver_raw}) does not match running copy ({installed_raw}); "
                    "restart the host or re-run the update check before updating."
                )
        if include_marketplaces and not inv.get("marketplace_ok"):
            raise UpdateError(str(inv.get("marketplace_error") or "Could not query host marketplaces."))
        return {"inventory": inv, "registration": details}

    def _install_verified_agy(
        self,
        verified: Any,
        staged_root: Path,
        env: Optional[Mapping[str, str]] = None,
        *,
        trust_path: Optional[Path] = None,
    ) -> None:
        work = Path(self.args.work_dir)
        root = Path(self.args.plugin_root).resolve()
        new_version = verified.host_entry.version
        environ = _env(env)
        sdir = state_dir("agy", environ)

        with _start_lock(sdir):
            preflight = self._recheck_before_activation_locked(
                verified, host="agy", installed_root=root, env=environ, trust_path=trust_path
            )
            prev_version = str(preflight["registration"].get("version") or "")
            if not prev_version:
                prev_version = str(read_local_manifest("agy", root).get("version") or "")

            self._safe_stage("validating", f"Validating verified token-usage {new_version}...")
            self.cli("plugin", "validate", "--strict", str(staged_root))

            self._safe_stage("backing_up", "Backing up the installed copy...")
            backup = work / "backup"
            if backup.exists():
                shutil.rmtree(backup)
            shutil.copytree(root, backup, symlinks=True)

            # Full rollback boundary starts before the FIRST destructive mutation.
            confirmed_success = False
            confirmed_rollback = False
            status_warning: Optional[str] = None
            try:
                self._safe_stage("uninstalling", "Uninstalling the old version...")
                self.cli("plugin", "uninstall", PLUGIN_NAME)

                self._safe_stage("installing", f"Installing verified token-usage {new_version}...")
                self.cli("plugin", "install", str(staged_root))
                post_inv = self._query_inventory("agy", environ)
                ok, reason, details = _resolve_active_registration(
                    "agy",
                    post_inv,
                    root,
                    environ,
                    expected_version=new_version,
                )
                if not ok:
                    raise UpdateError(reason)
                active_root = Path(details["path"]).resolve()
                files_ok, files_err = _verify_installed_files_match(staged_root, active_root)
                if not files_ok:
                    raise UpdateError(files_err)
                confirmed_success = True
                refreshed = self._refresh_agy_mcp()
                status_warning = self._safe_finish(
                    "succeeded",
                    f"Updated token-usage to {new_version}. "
                    + (
                        "The MCP server was reloaded."
                        if refreshed
                        else "Restart token-usage_token-usage-mcp under MCP Servers settings (or restart Antigravity) to load it."
                    ),
                    to_version=new_version,
                    restart_required=not refreshed,
                )
            except Exception as exc:
                # State-verified recovery: a timeout, nonzero exit, or status-write
                # error may still have activated the target version cleanly.
                check_inv = self._query_inventory("agy", environ)
                ok_new, _, det_new = _resolve_active_registration(
                    "agy", check_inv, root, environ, expected_version=new_version
                )
                if ok_new:
                    new_active = Path(det_new["path"]).resolve()
                    f_ok, _ = _verify_installed_files_match(staged_root, new_active)
                    if f_ok:
                        confirmed_success = True
                        refreshed = self._refresh_agy_mcp()
                        self._safe_finish(
                            "succeeded",
                            f"Updated token-usage to {new_version} (logging error: {exc}). "
                            + (
                                "The MCP server was reloaded."
                                if refreshed
                                else "Restart token-usage_token-usage-mcp under MCP Servers settings (or restart Antigravity) to load it."
                            ),
                            to_version=new_version,
                            restart_required=not refreshed,
                        )
                        shutil.rmtree(backup, ignore_errors=True)
                        return

                self._safe_stage("rolling_back", "Install failed; restoring the previous version...")
                rollback_err: Optional[str] = None
                try:
                    self.cli("plugin", "install", str(backup), check=True)
                except UpdateError as exc2:
                    rollback_err = str(exc2)
                rb_inv = self._query_inventory("agy", environ)
                ok_old, reason_old, det_old = _resolve_active_registration(
                    "agy",
                    rb_inv,
                    root,
                    environ,
                    expected_version=prev_version or None,
                )
                files_restored = False
                if ok_old:
                    files_restored, reason_old = _verify_installed_files_match(backup, Path(det_old["path"]).resolve())
                if ok_old and files_restored:
                    confirmed_rollback = True
                    shutil.rmtree(backup, ignore_errors=True)
                    raise UpdateError(f"{exc}; the previous version was restored.") from None
                state_desc = _format_observed_state(rb_inv)
                detail = rollback_err or reason_old or "restoration could not be verified"
                raise UpdateError(
                    f"{exc}; restoring the previous version also failed ({detail}; {state_desc}). "
                    f"A backup is kept at {backup}; reinstall it with `agy plugin install {backup}`."
                ) from None

            if confirmed_success or confirmed_rollback:
                shutil.rmtree(backup, ignore_errors=True)
            if status_warning:
                print(f"[{_now_iso()}] warning: {status_warning}", flush=True)

    @staticmethod
    def _claude_release_seq_key(name: str) -> Tuple[int, int, str]:
        prefix = name.split("-", 1)[0]
        if prefix.isdigit():
            return (1, int(prefix), name)
        return (0, 0, name)

    @staticmethod
    def _prune_old_claude_releases(releases_dir: Path, keep_names: Sequence[str], *, retain_extra: int = 0) -> None:
        if not releases_dir.is_dir():
            return
        keep = {n for n in keep_names if n}
        inactive = []
        for child in releases_dir.iterdir():
            # Ignore dot-prefixed staging/metadata directories.
            if child.name.startswith(".") or not child.is_dir():
                continue
            if child.name in keep:
                continue
            inactive.append(child)
        # Sort inactive releases by numeric sequence descending so 9 -> 10 -> 11
        # and 99 -> 100 -> 101 prune strictly oldest-first.
        inactive.sort(key=lambda p: _Helper._claude_release_seq_key(p.name), reverse=True)
        for child in inactive[retain_extra:]:
            shutil.rmtree(child, ignore_errors=True)

    def _install_verified_claude(
        self,
        verified: Any,
        staged_root: Path,
        env: Optional[Mapping[str, str]] = None,
        *,
        trust_path: Optional[Path] = None,
    ) -> None:
        new_version = verified.host_entry.version
        seq = verified.release_sequence
        mp_dir = local_marketplace_dir("claude", env)
        if mp_dir is None:
            raise UpdateError("Could not resolve Claude Code local marketplace directory.")
        environ = _env(env)
        sdir = state_dir("claude", environ)
        work = Path(self.args.work_dir)
        data_dir = _claude_data_dir(environ)
        marketplace_name = self.args.marketplace or SUPPORTED_MARKETPLACE
        if marketplace_name != SUPPORTED_MARKETPLACE:
            raise UpdateError(
                f"Unsupported Claude Code marketplace {marketplace_name!r}; expected {SUPPORTED_MARKETPLACE!r}."
            )
        plugin_id = f"{PLUGIN_NAME}@{marketplace_name}"
        scope_args = ["--scope", self.args.scope] if self.args.scope else []
        scope_hint = f" --scope {self.args.scope}" if self.args.scope else ""
        running_root = Path(self.args.plugin_root).resolve()

        with _start_lock(sdir):
            preflight = self._recheck_before_activation_locked(
                verified,
                host="claude",
                installed_root=running_root,
                env=environ,
                trust_path=trust_path,
                marketplace=marketplace_name,
                scope=self.args.scope or None,
                include_marketplaces=True,
            )
            if _is_symlink_or_junction_path(mp_dir):
                raise UpdateError(f"Refusing symlinked or junctioned local marketplace path: {mp_dir}")

            prev_reg = preflight["registration"]
            prev_version = str(prev_reg.get("version") or "")
            parsed_mp = preflight["inventory"]["marketplaces"] or []
            existing_mp = None
            for item in parsed_mp:
                if isinstance(item, dict) and item.get("name") == marketplace_name:
                    existing_mp = item
                    break

            same_local_mp = (
                isinstance(existing_mp, dict)
                and existing_mp.get("source") == "directory"
                and _same_path(existing_mp.get("path") or existing_mp.get("installLocation"), mp_dir)
            )

            # Place rollback copies outside CLAUDE_PLUGIN_DATA so marketplace
            # removal cannot wipe our recovery artifacts.
            recovery_parent = mp_dir.parent
            recovery_parent.mkdir(parents=True, exist_ok=True)
            rollback_mp = work / "backup_claude_mp"
            backup_data_dir = work / "backup_claude_data"
            try:
                if data_dir.resolve() in work.resolve().parents or work.resolve() == data_dir.resolve():
                    recovery_base = recovery_parent / f".recovery-{os.getpid()}"
                    recovery_base.mkdir(parents=True, exist_ok=True)
                    if hasattr(os, "chmod") and hasattr(os, "getuid"):
                        os.chmod(recovery_base, 0o700)
                    rollback_mp = recovery_base / "backup_claude_mp"
                    backup_data_dir = recovery_base / "backup_claude_data"
            except OSError:
                pass

            captured_data: List[str] = []
            had_rollback_mp = False
            if not same_local_mp and existing_mp is not None:
                # Capture a usable local reinstall copy and consistent user-data snapshot
                # BEFORE any metadata write or destructive CLI call.
                captured_data = _snapshot_user_data(data_dir, backup_data_dir)
                if rollback_mp.exists():
                    shutil.rmtree(rollback_mp)
                rb_rel_name = f"rollback-{prev_version or 'prev'}"
                rb_rel_dir = rollback_mp / "releases" / rb_rel_name
                rb_rel_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(running_root, rb_rel_dir, symlinks=True)
                rb_meta = rollback_mp / ".claude-plugin"
                rb_meta.mkdir(parents=True, exist_ok=True)
                (rb_meta / "marketplace.json").write_text(
                    json.dumps(
                        {
                            "name": marketplace_name,
                            "owner": {"name": "Theodore Y. Ts'o"},
                            "metadata": {
                                "description": "Local rollback copy of token-usage",
                                "version": prev_version or "0.0.0",
                            },
                            "plugins": [
                                {
                                    "name": PLUGIN_NAME,
                                    "source": f"./releases/{rb_rel_name}",
                                    "description": "Token usage and cost attribution for Claude Code",
                                    "version": prev_version or "0.0.0",
                                }
                            ],
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                had_rollback_mp = True

            releases_dir = mp_dir / "releases"
            rel_name = f"{seq}-{new_version}"
            target_rel = releases_dir / rel_name
            mp_meta_dir = mp_dir / ".claude-plugin"
            mp_json_path = mp_meta_dir / "marketplace.json"
            old_mp_json = mp_json_path.read_text(encoding="utf-8") if mp_json_path.is_file() else None
            previous_active_name: Optional[str] = None
            if old_mp_json is not None:
                try:
                    old_mp_doc = json.loads(old_mp_json)
                    for p in old_mp_doc.get("plugins", []):
                        if isinstance(p, dict) and p.get("name") == PLUGIN_NAME:
                            src_str = str(p.get("source") or "")
                            if src_str.startswith("./releases/"):
                                previous_active_name = src_str[len("./releases/"):].strip("/")
                            break
                except ValueError:
                    pass
            running_rel_name: Optional[str] = None
            try:
                rel_to_releases = running_root.relative_to(releases_dir.resolve())
                if rel_to_releases.parts:
                    running_rel_name = rel_to_releases.parts[0]
            except ValueError:
                pass

            confirmed_success = False
            confirmed_rollback = False
            status_warning: Optional[str] = None
            created_target_rel = False
            uninstalled = False

            def _cleanup_claude_backups() -> None:
                if had_rollback_mp and rollback_mp.exists():
                    shutil.rmtree(rollback_mp, ignore_errors=True)
                if backup_data_dir.exists():
                    shutil.rmtree(backup_data_dir, ignore_errors=True)
                parent = rollback_mp.parent
                if parent != work and parent.name.startswith(".recovery-"):
                    try:
                        parent.rmdir()
                    except OSError:
                        pass

            def _confirm_claude_target() -> Tuple[bool, str]:
                post_inv = self._query_inventory("claude", environ, marketplace=marketplace_name)
                if not post_inv.get("ok"):
                    return False, str(post_inv.get("error") or "`claude plugin list --json` failed after install.")
                ok, reason, details = _resolve_active_registration(
                    "claude",
                    post_inv,
                    target_rel,
                    environ,
                    marketplace=marketplace_name,
                    scope=self.args.scope or None,
                    cli_cwd=getattr(self.args, "cli_cwd", "") or None,
                    expected_version=new_version,
                    expected_read_from=target_rel,
                )
                if not ok:
                    return False, reason
                active_install_path = details.get("install_path")
                if active_install_path:
                    f_ok, f_err = _verify_installed_files_match(staged_root, Path(active_install_path))
                    if not f_ok:
                        return False, f_err
                rf_ok, rf_err = _verify_installed_files_match(staged_root, target_rel)
                if not rf_ok:
                    return False, rf_err
                if captured_data:
                    d_ok, d_err = _verify_user_data_present(backup_data_dir, data_dir, captured_data)
                    if not d_ok:
                        return False, d_err
                keep = _claude_release_keep_names(
                    post_inv, releases_dir, rel_name, previous_active_name, running_rel_name
                )
                if keep is not None:
                    self._prune_old_claude_releases(releases_dir, keep)
                return True, ""

            try:
                # Full rollback boundary begins before staging into mp_dir and metadata writes.
                releases_dir.mkdir(parents=True, exist_ok=True)
                if hasattr(os, "chmod") and hasattr(os, "getuid"):
                    os.chmod(mp_dir, 0o700)
                mp_meta_dir.mkdir(parents=True, exist_ok=True)

                stage_tmp = releases_dir / f".staging-{rel_name}-{os.getpid()}"
                if stage_tmp.exists():
                    shutil.rmtree(stage_tmp)
                shutil.copytree(staged_root, stage_tmp)
                if target_rel.exists():
                    shutil.rmtree(target_rel)
                os.replace(stage_tmp, target_rel)
                created_target_rel = True

                mp_doc = {
                    "name": marketplace_name,
                    "owner": {"name": "Theodore Y. Ts'o"},
                    "metadata": {"description": "Verified local token-usage marketplace", "version": new_version},
                    "plugins": [
                        {
                            "name": PLUGIN_NAME,
                            "source": f"./releases/{rel_name}",
                            "description": "Token usage and cost attribution for Claude Code",
                            "version": new_version,
                        }
                    ],
                }
                mp_json_tmp = mp_meta_dir / f".marketplace.json.{os.getpid()}.tmp"
                mp_json_tmp.write_text(json.dumps(mp_doc, indent=2) + "\n", encoding="utf-8")
                os.replace(mp_json_tmp, mp_json_path)

                self._safe_stage("installing", f"Installing verified {plugin_id} ({new_version}) locally...")
                if same_local_mp:
                    self.cli("plugin", "marketplace", "update", marketplace_name)
                    self.cli("plugin", "update", plugin_id, *scope_args)
                else:
                    if existing_mp is not None:
                        # CRITICAL: always pass --keep-data so CLAUDE_PLUGIN_DATA survives!
                        self.cli("plugin", "uninstall", "--keep-data", plugin_id, *scope_args)
                        uninstalled = True
                        after_un_inv = self._query_inventory("claude", environ, marketplace=marketplace_name)
                        if not after_un_inv.get("ok"):
                            raise UpdateError(
                                "Could not verify marketplace is empty after uninstall: "
                                f"{after_un_inv.get('error')}"
                            )
                        remaining = [
                            e for e in after_un_inv["entries"]
                            if _claude_entry_marketplace(e) == marketplace_name
                        ]
                        if remaining:
                            raise UpdateError(
                                f"Refusing to remove marketplace {marketplace_name!r}: "
                                f"{len(remaining)} registration(s) still reference it."
                            )
                        self.cli("plugin", "marketplace", "remove", marketplace_name)
                    self.cli("plugin", "marketplace", "add", str(mp_dir))
                    self.cli("plugin", "install", plugin_id, *scope_args)

                ok_post, reason_post = _confirm_claude_target()
                if not ok_post:
                    raise UpdateError(reason_post)

                confirmed_success = True
                status_warning = self._safe_finish(
                    "succeeded",
                    f"Updated {plugin_id} to {new_version}. Restart Claude Code to load it.",
                    to_version=new_version,
                    restart_required=True,
                )
            except Exception as exc:
                # Re-query before rolling back in case a command mutated state before exiting nonzero.
                ok_new, _ = _confirm_claude_target()
                if ok_new:
                    confirmed_success = True
                    self._safe_finish(
                        "succeeded",
                        f"Updated {plugin_id} to {new_version} (logging error: {exc}). Restart Claude Code to load it.",
                        to_version=new_version,
                        restart_required=True,
                    )
                    _cleanup_claude_backups()
                    return

                self._safe_stage("rolling_back", "Install failed; restoring the previous local state...")
                # Restore user data only if missing/damaged; never roll back release-trust.json.
                data_ok, data_err = _restore_user_data_if_needed(backup_data_dir, data_dir, captured_data)

                if old_mp_json is not None and mp_meta_dir.is_dir():
                    try:
                        mp_json_path.write_text(old_mp_json, encoding="utf-8")
                    except OSError:
                        pass

                rb_err: Optional[str] = None
                if same_local_mp and old_mp_json is not None:
                    try:
                        self.cli("plugin", "marketplace", "update", marketplace_name, check=True)
                        self.cli("plugin", "update", plugin_id, *scope_args, check=True)
                    except UpdateError as exc2:
                        rb_err = str(exc2)
                    rb_inv = self._query_inventory("claude", environ, marketplace=marketplace_name)
                    ok_old, reason_old, _ = _resolve_active_registration(
                        "claude",
                        rb_inv,
                        running_root,
                        environ,
                        marketplace=marketplace_name,
                        scope=self.args.scope or None,
                        cli_cwd=getattr(self.args, "cli_cwd", "") or None,
                        expected_version=prev_version or None,
                    )
                    if ok_old and data_ok:
                        if created_target_rel and target_rel.exists():
                            shutil.rmtree(target_rel, ignore_errors=True)
                        confirmed_rollback = True
                        _cleanup_claude_backups()
                        raise UpdateError(f"{exc}; previous local Claude Code state was restored.") from None
                    state_desc = _format_observed_state(rb_inv)
                    raise UpdateError(
                        f"{exc}; restoring previous local state failed "
                        f"({rb_err or reason_old or data_err}; {state_desc}). "
                        f"Re-run `claude plugin marketplace update {marketplace_name}` and "
                        f"`claude plugin update {plugin_id}{scope_hint}`."
                    ) from None

                if had_rollback_mp:
                    rb_inv = self._query_inventory(
                        "claude", environ, marketplace=marketplace_name, include_marketplaces=True
                    )
                    has_mp = any(
                        isinstance(m, dict) and m.get("name") == marketplace_name
                        for m in (rb_inv.get("marketplaces") or [])
                    )
                    if rb_inv.get("marketplace_ok") and not has_mp:
                        try:
                            self.cli("plugin", "marketplace", "add", str(rollback_mp), check=True)
                            self.cli("plugin", "install", plugin_id, *scope_args, check=True)
                        except UpdateError as exc2:
                            rb_err = str(exc2)
                    elif rb_inv.get("marketplace_ok") and has_mp and not rb_inv.get("plugin_entries"):
                        # Marketplace is registered locally (or pointing elsewhere); only reinstall if it matches rollback_mp.
                        mp_entry = next(
                            (m for m in (rb_inv.get("marketplaces") or []) if m.get("name") == marketplace_name),
                            {},
                        )
                        if _same_path(mp_entry.get("path") or mp_entry.get("installLocation"), rollback_mp):
                            try:
                                self.cli("plugin", "install", plugin_id, *scope_args, check=True)
                            except UpdateError as exc2:
                                rb_err = str(exc2)
                    rb_after = self._query_inventory("claude", environ, marketplace=marketplace_name)
                    rb_rel = rollback_mp / "releases" / f"rollback-{prev_version or 'prev'}"
                    ok_old, reason_old, _ = _resolve_active_registration(
                        "claude",
                        rb_after,
                        rb_rel,
                        environ,
                        marketplace=marketplace_name,
                        scope=self.args.scope or None,
                        cli_cwd=getattr(self.args, "cli_cwd", "") or None,
                        expected_version=prev_version or None,
                        expected_read_from=rb_rel,
                    )
                    if ok_old and data_ok:
                        confirmed_rollback = True
                        raise UpdateError(
                            f"{exc}; previous version {prev_version or 'copy'} was restored locally from {rollback_mp} "
                            "(kept on disk so Claude Code can continue reading it)."
                        ) from None
                    state_desc = _format_observed_state(rb_after)
                    recovery_note = (
                        f"Local recovery copy is kept at {rollback_mp}"
                        + (f" and user data backup at {backup_data_dir}" if captured_data else "")
                        + f". Restore locally with: `claude plugin marketplace add \"{rollback_mp}\"` "
                        + f"and `claude plugin install {plugin_id}{scope_hint}`."
                    )
                    raise UpdateError(
                        f"{exc}; automatic restoration failed "
                        f"({rb_err or reason_old or data_err}; {state_desc}). {recovery_note}"
                    ) from None

                rb_after = self._query_inventory("claude", environ, marketplace=marketplace_name)
                state_desc = _format_observed_state(rb_after)
                raise UpdateError(
                    f"{exc}; restoration could not be completed ({state_desc}). "
                    f"Re-add local marketplace `{mp_dir}` with `claude plugin marketplace add \"{mp_dir}\"` "
                    f"and run `claude plugin install {plugin_id}{scope_hint}`."
                ) from None

            if confirmed_success or confirmed_rollback:
                _cleanup_claude_backups()
            if status_warning:
                print(f"[{_now_iso()}] warning: {status_warning}", flush=True)

    def _install_verified_codex(
        self,
        verified: Any,
        staged_root: Path,
        env: Optional[Mapping[str, str]] = None,
        *,
        trust_path: Optional[Path] = None,
    ) -> None:
        new_version = verified.host_entry.version
        mp_dir = local_marketplace_dir("codex", env)
        if mp_dir is None:
            raise UpdateError("Could not resolve Codex local marketplace directory.")
        environ = _env(env)
        sdir = state_dir("codex", environ)
        work = Path(self.args.work_dir)
        marketplace_name = self.args.marketplace or SUPPORTED_MARKETPLACE
        if marketplace_name != SUPPORTED_MARKETPLACE:
            raise UpdateError(
                f"Unsupported Codex marketplace {marketplace_name!r}; expected {SUPPORTED_MARKETPLACE!r}."
            )
        plugin_id = f"{PLUGIN_NAME}@{marketplace_name}"
        running_root = Path(self.args.plugin_root).resolve()

        with _start_lock(sdir):
            preflight = self._recheck_before_activation_locked(
                verified,
                host="codex",
                installed_root=running_root,
                env=environ,
                trust_path=trust_path,
                marketplace=marketplace_name,
                include_marketplaces=True,
            )
            if _is_symlink_or_junction_path(mp_dir):
                raise UpdateError(f"Refusing symlinked or junctioned local marketplace path: {mp_dir}")

            prev_version = str(preflight["registration"].get("version") or "")
            items = preflight["inventory"]["marketplaces"] or []
            existing_mp = None
            for item in items:
                if isinstance(item, dict) and item.get("name") == marketplace_name:
                    existing_mp = item
                    break

            src_info = existing_mp.get("marketplaceSource") if isinstance(existing_mp, dict) else None
            same_local_mp = (
                isinstance(src_info, dict)
                and src_info.get("sourceType") == "local"
                and _same_path(src_info.get("source") or existing_mp.get("root"), mp_dir)
            )

            backup_mp = work / "backup_codex_mp"
            if backup_mp.exists():
                shutil.rmtree(backup_mp)
            had_prev_mp = mp_dir.is_dir()
            has_rollback_copy = False
            if had_prev_mp:
                shutil.copytree(mp_dir, backup_mp, symlinks=True)
                has_rollback_copy = True
            elif running_root.is_dir():
                # First remote-to-local migration: capture running copy so rollback
                # can restore locally without touching the network.
                shutil.copytree(running_root, backup_mp, symlinks=True)
                has_rollback_copy = True

            confirmed_success = False
            confirmed_rollback = False
            status_warning: Optional[str] = None
            expected_cache = _codex_cache_dir(environ) / marketplace_name / PLUGIN_NAME / new_version

            def _confirm_codex_target() -> Tuple[bool, str]:
                post_inv = self._query_inventory("codex", environ, marketplace=marketplace_name)
                if not post_inv.get("ok"):
                    return False, str(post_inv.get("error") or "`codex plugin list --json` failed after install.")
                ok, reason, details = _resolve_active_registration(
                    "codex",
                    post_inv,
                    expected_cache,
                    environ,
                    marketplace=marketplace_name,
                    expected_version=new_version,
                    expected_mp_dir=mp_dir,
                    require_cache_exists=True,
                )
                if not ok:
                    return False, reason
                active_cache = details.get("cache_path") or expected_cache
                f_ok, f_err = _verify_installed_files_match(staged_root, Path(active_cache))
                if not f_ok:
                    return False, f_err
                return True, ""

            try:
                # Full rollback boundary begins before replacing mp_dir.
                mp_dir.parent.mkdir(parents=True, exist_ok=True)
                stage_mp = mp_dir.parent / f".staging-{marketplace_name}-{os.getpid()}"
                if stage_mp.exists():
                    shutil.rmtree(stage_mp)
                shutil.copytree(staged_root, stage_mp)
                if mp_dir.exists():
                    shutil.rmtree(mp_dir)
                os.replace(stage_mp, mp_dir)
                if hasattr(os, "chmod") and hasattr(os, "getuid"):
                    os.chmod(mp_dir, 0o700)

                self._safe_stage("installing", f"Installing verified {plugin_id} ({new_version}) locally...")
                if not same_local_mp:
                    if existing_mp is not None:
                        self.cli("plugin", "marketplace", "remove", marketplace_name)
                    self.cli("plugin", "marketplace", "add", str(mp_dir))
                self.cli("plugin", "add", plugin_id)

                ok_post, reason_post = _confirm_codex_target()
                if not ok_post:
                    raise UpdateError(reason_post)

                confirmed_success = True
                status_warning = self._safe_finish(
                    "succeeded",
                    f"Updated {plugin_id} to {new_version}. Start a new Codex session to load it.",
                    to_version=new_version,
                    restart_required=True,
                )
            except Exception as exc:
                ok_new, _ = _confirm_codex_target()
                if ok_new:
                    confirmed_success = True
                    self._safe_finish(
                        "succeeded",
                        f"Updated {plugin_id} to {new_version} (logging error: {exc}). Start a new Codex session to load it.",
                        to_version=new_version,
                        restart_required=True,
                    )
                    if backup_mp.exists():
                        shutil.rmtree(backup_mp, ignore_errors=True)
                    return

                self._safe_stage("rolling_back", "Install failed; restoring the previous local Codex state...")
                rb_err: Optional[str] = None
                if has_rollback_copy and backup_mp.is_dir():
                    try:
                        if mp_dir.exists():
                            shutil.rmtree(mp_dir)
                        shutil.copytree(backup_mp, mp_dir, symlinks=True)
                        if not same_local_mp:
                            rb_mp_inv = self._query_inventory(
                                "codex", environ, marketplace=marketplace_name, include_marketplaces=True
                            )
                            has_mp = any(
                                isinstance(m, dict) and m.get("name") == marketplace_name
                                for m in (rb_mp_inv.get("marketplaces") or [])
                            )
                            if rb_mp_inv.get("marketplace_ok") and has_mp:
                                self.cli("plugin", "marketplace", "remove", marketplace_name, check=True)
                            self.cli("plugin", "marketplace", "add", str(mp_dir), check=True)
                        self.cli("plugin", "add", plugin_id, check=True)
                    except (OSError, UpdateError) as exc2:
                        rb_err = str(exc2)

                rb_inv = self._query_inventory("codex", environ, marketplace=marketplace_name)
                prev_cache = (
                    _codex_cache_dir(environ) / marketplace_name / PLUGIN_NAME / prev_version
                    if prev_version
                    else running_root
                )
                ok_old, reason_old, det_old = _resolve_active_registration(
                    "codex",
                    rb_inv,
                    prev_cache,
                    environ,
                    marketplace=marketplace_name,
                    expected_version=prev_version or None,
                    expected_mp_dir=mp_dir if has_rollback_copy else None,
                    require_cache_exists=True,
                )
                files_restored = False
                if ok_old and has_rollback_copy:
                    files_restored, reason_old = _verify_installed_files_match(
                        backup_mp, Path(det_old.get("cache_path") or prev_cache)
                    )
                if ok_old and files_restored and not rb_err:
                    confirmed_rollback = True
                    shutil.rmtree(backup_mp, ignore_errors=True)
                    raise UpdateError(f"{exc}; previous local Codex marketplace state was restored.") from None

                state_desc = _format_observed_state(rb_inv)
                backup_note = (
                    f"Backup is kept at {backup_mp}. Restore locally with: "
                    f"`codex plugin marketplace add \"{backup_mp}\"` and `codex plugin add {plugin_id}`."
                    if has_rollback_copy and backup_mp.is_dir()
                    else "No local rollback backup was available."
                )
                raise UpdateError(
                    f"{exc}; previous Codex state was NOT confirmed restored "
                    f"({rb_err or reason_old}; {state_desc}). {backup_note}"
                ) from None

            if confirmed_success or confirmed_rollback:
                shutil.rmtree(backup_mp, ignore_errors=True)
            if status_warning:
                print(f"[{_now_iso()}] warning: {status_warning}", flush=True)

    # -- agy / claude / codex verified entry points ------------------------

    def _run_verified(self, host: str) -> None:
        rm = _load_local_module("release_manifest", Path(__file__).resolve().parent)
        root = Path(self.args.plugin_root)
        try:
            installed_version = read_local_manifest(host, root).get("version")
        except (OSError, ValueError):
            installed_version = None
        tpath = trust_state_path(host)
        verified, staged_root = self.verify_and_stage_release(
            trusted_keys=rm.production_trusted_keys(),
            trust_path=tpath,
            expected_manifest_sha256=(getattr(self.args, "expected_manifest_sha256", "") or None),
            installed_version=installed_version,
        )
        self.status["to_version"] = verified.host_entry.version
        if host == "agy":
            self._install_verified_agy(verified, staged_root, trust_path=tpath)
        elif host == "claude":
            self._install_verified_claude(verified, staged_root, trust_path=tpath)
        elif host == "codex":
            self._install_verified_codex(verified, staged_root, trust_path=tpath)
        else:
            raise UpdateError(f"Unsupported host {host!r}")

    def run_agy(self) -> None:
        self._run_verified("agy")

    def _refresh_agy_mcp(self) -> bool:
        token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        address = os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "localhost:5387"
        if not token or not _is_loopback_address(address):
            return False
        url = f"http://{address}/exa.language_server_pb.LanguageServerService/RefreshMcpServers"
        req = urllib.request.Request(
            url,
            data=json.dumps({"serverName": "token-usage_token-usage-mcp"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-codeium-csrf-token": token},
            method="POST",
        )
        try:
            with _open_local(req, timeout=10):
                return True
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            return False

    # -- Claude Code -------------------------------------------------------

    def run_claude(self) -> None:
        self._run_verified("claude")

    # -- Codex -------------------------------------------------------------

    def run_codex(self) -> None:
        self._run_verified("codex")

    def run(self) -> int:
        try:
            {"agy": self.run_agy, "claude": self.run_claude, "codex": self.run_codex}[self.args.host]()
            return 0
        except (UpdateError, OSError, ValueError, subprocess.SubprocessError, urllib.error.URLError, http.client.HTTPException) as exc:
            self.finish("failed", str(exc))
            return 1
        except Exception:
            traceback.print_exc()
            self.finish("failed", "Update failed due to an unexpected internal error. Check the update log for details.")
            return 1
        finally:
            helper = Path(__file__).resolve()
            if helper.name == "self_update_helper.py":
                for fname in ("self_update_helper.py", "release_manifest.py", "signature_verify.py", "trust_state.py"):
                    try:
                        (helper.parent / fname).unlink()
                    except OSError:
                        pass
                shutil.rmtree(helper.parent / "_vendor", ignore_errors=True)
                shutil.rmtree(helper.parent / "__pycache__", ignore_errors=True)
            work = Path(self.args.work_dir)
            shutil.rmtree(work / "new", ignore_errors=True)
            try:
                work.rmdir()
            except OSError:
                pass


def _parse_helper_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run-helper", action="store_true", required=True)
    p.add_argument("--host", choices=sorted(HOSTS), required=True)
    p.add_argument("--plugin-root", required=True)
    p.add_argument("--cli", required=True)
    p.add_argument("--plugin-id", default=PLUGIN_NAME)
    p.add_argument("--marketplace", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", default=DEFAULT_REF)
    p.add_argument("--work-dir", required=True)
    p.add_argument("--status-file", required=True)
    p.add_argument("--cli-cwd", default="")
    p.add_argument("--expected-manifest-sha256", default="")
    return p.parse_args(list(argv))


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_helper_args(sys.argv[1:] if argv is None else argv)
    return _Helper(args).run()


if __name__ == "__main__":
    # Register this isolated entry script under "self_update" so sibling
    # modules (e.g. trust_state._load_self_update) reuse it cleanly under -I.
    sys.modules["self_update"] = sys.modules[__name__]
    sys.exit(main())
