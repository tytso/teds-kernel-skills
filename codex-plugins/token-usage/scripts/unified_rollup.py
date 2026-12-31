#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Shared SQLite rollup publisher, hardened reader, and cross-profile aggregator.

This module is carried byte-for-byte by the Antigravity (agy), Claude Code,
and Codex variants of the token-usage plugin.  Each opted-in profile publishes
its own self-contained Format 1 SQLite rollup file:

    <rollup_dir>/<harness>.<source_id>.sqlite3

and reads peer rollup files to assemble a Unified view (combined tokens, cost,
per-source breakdown, UTC streaks, 8-week ISO series, and activity heatmap)
without any plugin parsing another harness's transcripts.

Zero dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import bisect
import contextlib
import enum
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import grp
    import pwd
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

FORMAT_VERSION = "1"

HARNESS_LABELS: Dict[str, str] = {
    "agy": "Antigravity",
    "claude": "Claude Code",
    "codex": "Codex",
}
HARNESS_ORDER: Tuple[str, ...] = ("agy", "claude", "codex")

# Storage and scan safety caps.
MAX_ROLLUP_FILES = 64
MAX_FILES_PER_HARNESS = 16
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_PUBLISHED_RECORD_BYTES = 1024 * 1024
MIN_FILE_BYTES = 100
MAX_ACTIVE_ROWS = 500_000
ARCHIVE_WARN_ROWS = 400_000
ARCHIVE_TARGET_ROWS = 400_000
ARCHIVE_KEEP_DAYS_DEFAULT = 180
ARCHIVE_KEEP_DAYS_MIN = 90
MAX_META_ROWS = 32
MAX_META_STR_LEN = 256
MAX_HEATMAP_DAYS = 366
MAX_PEER_CACHE_ENTRIES = 64

# Reader CPU/time budgets.
PROGRESS_STEPS_INTERVAL = 10_000
MAX_VM_STEPS = 20_000_000
PER_FILE_TIMEOUT_SECONDS = 5.0
TOTAL_READ_BUDGET_SECONDS = 8.0

# Freshness and staleness thresholds.
VERIFIED_REFRESH_INTERVAL_SECONDS = 15 * 60
STALE_SHORT_WINDOW_SECONDS = 60 * 60
STALE_LONG_WINDOW_SECONDS = 24 * 60 * 60
EVICTABLE_STALE_SECONDS = 7 * 24 * 60 * 60
STALE_TMP_AGE_SECONDS = 60 * 60
LOCK_TIMEOUT_SECONDS = 8.0

# Value bounds enforced on every peer row and accumulated total.
MAX_TOKENS_PER_ROW = 10**12
MAX_TOTAL_TOKENS = (1 << 53) - 1  # Exact IEEE-754 double / JS safe integer
MAX_CALLS_PER_ROW = 10**7
MAX_TOTAL_CALLS = 10**9
MAX_ARCHIVED_SESSIONS = 10**8
MAX_COST_PER_ROW = 1e7
MAX_TOTAL_COST = 1e9

# Pinned Format 1 schema: strictly two WITHOUT ROWID tables (2 rows in sqlite_master).
META_DDL = "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID"
BUCKETS_DDL = (
    "CREATE TABLE buckets("
    "bucket TEXT NOT NULL, "
    "session_num INTEGER NOT NULL, "
    "total_tokens INTEGER NOT NULL, "
    "output_tokens INTEGER NOT NULL, "
    "calls INTEGER NOT NULL, "
    "priced_calls INTEGER NOT NULL, "
    "cost_usd REAL NOT NULL, "
    "PRIMARY KEY (bucket, session_num)"
    ") WITHOUT ROWID"
)

ARCHIVE_META_KEYS: Tuple[str, ...] = (
    "archived_before",
    "archived_total_tokens",
    "archived_output_tokens",
    "archived_calls",
    "archived_priced_calls",
    "archived_sessions",
    "archived_cost_usd",
)

ACTIVE_FILENAME_RE = re.compile(r"^(agy|claude|codex)\.([0-9a-f]{16})\.sqlite3$", re.ASCII)
ARCHIVE_FILENAME_RE = re.compile(r"^(agy|claude|codex)\.([0-9a-f]{16})\.([0-9]{8})_([0-9]{8})\.sqlite3$", re.ASCII)
SOURCE_ID_RE = re.compile(r"^[0-9a-f]{16}$", re.ASCII)
HOST_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.ASCII)
WATERMARK_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
ISO_UTC_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})Z$", re.ASCII)
DATE_UTC_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$", re.ASCII)
PLUGIN_VERSION_RE = re.compile(r"^[0-9A-Za-z._-]{1,32}$", re.ASCII)
CATALOG_STR_RE = re.compile(r"^[0-9A-Za-z._|:-]{1,96}$", re.ASCII)
PROFILE_LABEL_RE = re.compile(r"^[0-9A-Za-z ._-]{1,32}$", re.ASCII)
DISALLOWED_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
SQLITE_ROLLBACK_VERSION = b"\x01\x01"

_ENV_EXPORT_ISOLATION_VARS: Tuple[str, ...] = (
    "TOKEN_USAGE_INDEX_DB",
    "TOKEN_USAGE_PREFS_FILE",
    "TOKEN_USAGE_PRICING_FILE",
    "TOKEN_USAGE_MODEL_CATALOG",
    "TOKEN_USAGE_MODEL_PRICING",
)

_ENV_DELETE_ISOLATION_VARS: Tuple[str, ...] = (
    "TOKEN_USAGE_PREFS_FILE",
    "TOKEN_USAGE_INDEX_DB",
)

_TRUTHY_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})

# SQLite authorizer action codes (stable C API constants).
_SQLITE_READ = getattr(sqlite3, "SQLITE_READ", 20)
_SQLITE_SELECT = getattr(sqlite3, "SQLITE_SELECT", 21)
_SQLITE_OK = getattr(sqlite3, "SQLITE_OK", 0)
_SQLITE_DENY = getattr(sqlite3, "SQLITE_DENY", 1)
_ALLOWED_READ_TABLES = frozenset({"meta", "buckets", "sqlite_master", "sqlite_schema", None})


# ---------------------------------------------------------------------------
# Basic validation & time helpers
# ---------------------------------------------------------------------------


def _resolve_env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return env if env is not None else os.environ


def _env_str(environ: Mapping[str, str], key: str) -> Optional[str]:
    raw = environ.get(key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def is_unified_disabled_by_env(env: Optional[Mapping[str, str]] = None) -> bool:
    raw = _env_str(_resolve_env(env), "TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP")
    return bool(raw) and raw.lower() not in _TRUTHY_FALSE_VALUES


def export_blocked_by_isolation_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True if test/override env vars point away from standard profile state without explicit rollup dir."""
    environ = _resolve_env(env)
    if _env_str(environ, "TOKEN_USAGE_ROLLUP_DIR"):
        return False
    return any(bool(_env_str(environ, k)) for k in _ENV_EXPORT_ISOLATION_VARS)


def delete_blocked_by_isolation_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True if prefs/index override env vars are set without explicit TOKEN_USAGE_ROLLUP_DIR."""
    environ = _resolve_env(env)
    if _env_str(environ, "TOKEN_USAGE_ROLLUP_DIR"):
        return False
    return any(bool(_env_str(environ, k)) for k in _ENV_DELETE_ISOLATION_VARS)


def validate_profile_label(raw: Optional[str]) -> str:
    """Validate and normalize a user-authored profile label (empty clears)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("profile_label must be a string.")
    if DISALLOWED_CHARS_RE.search(raw):
        raise ValueError("profile_label contains disallowed control characters.")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if not PROFILE_LABEL_RE.fullmatch(cleaned):
        raise ValueError(
            "profile_label must be 1-32 ASCII characters (letters, digits, spaces, '.', '_', '-')."
        )
    return cleaned


def validate_source_id(raw: Any) -> str:
    if not isinstance(raw, str) or not SOURCE_ID_RE.fullmatch(raw):
        raise ValueError("source_id must be a 16-character lowercase hex string.")
    return raw


def validate_harness(raw: Any) -> str:
    if not isinstance(raw, str) or raw not in HARNESS_LABELS:
        raise ValueError(f"Unknown harness {raw!r}; expected one of {', '.join(HARNESS_ORDER)}.")
    return raw


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    m = ISO_UTC_RE.fullmatch(raw)
    if not m:
        return None
    try:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def _is_quarter_iso_utc(raw: str) -> bool:
    dt = _parse_iso_utc(raw)
    return dt is not None and dt.minute in (0, 15, 30, 45) and dt.second == 0


def _parse_date_utc(raw: str) -> Optional[date]:
    if not isinstance(raw, str):
        return None
    m = DATE_UTC_RE.fullmatch(raw)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _as_utc(dt: Optional[datetime] = None) -> datetime:
    """Normalize a datetime (treating naive datetimes as UTC) into timezone-aware UTC."""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    return _as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def floor_bucket_15m(dt: datetime) -> str:
    """Return the UTC 15-minute floor key 'YYYY-MM-DDTHH:MM' for a datetime."""
    utc = _as_utc(dt)
    minute = (utc.minute // 15) * 15
    return utc.strftime("%Y-%m-%dT%H:") + f"{minute:02d}"


def bucket_15m_to_iso(bucket: str) -> str:
    return bucket + ":00Z"


def bucket_15m_to_datetime(bucket: str) -> datetime:
    return datetime(
        int(bucket[0:4]),
        int(bucket[5:7]),
        int(bucket[8:10]),
        int(bucket[11:13]),
        int(bucket[14:16]),
        tzinfo=timezone.utc,
    )


def _validate_bucket_15m(b: Any, max_bucket_str: Optional[str] = None) -> bool:
    if type(b) is not str or len(b) != 16:
        return False
    if b[4] != "-" or b[7] != "-" or b[10] != "T" or b[13] != ":":
        return False
    if b[14:16] not in ("00", "15", "30", "45"):
        return False
    ys, ms, ds, hs = b[0:4], b[5:7], b[8:10], b[11:13]
    if not (
        ys.isascii()
        and ys.isdigit()
        and ms.isascii()
        and ms.isdigit()
        and ds.isascii()
        and ds.isdigit()
        and hs.isascii()
        and hs.isdigit()
    ):
        return False
    try:
        y, mo, d, h = int(ys), int(ms), int(ds), int(hs)
        if y < 1970 or h > 23:
            return False
        date(y, mo, d)
    except ValueError:
        return False
    if max_bucket_str is not None and b > max_bucket_str:
        return False
    return True


def _has_unsafe_path_chars(raw: str) -> bool:
    if not raw or DISALLOWED_CHARS_RE.search(raw):
        return True
    # Reject UNC / double-slash / mixed-slash network paths (\\, //, /\, \/).
    if len(raw) >= 2 and raw[0] in ("\\", "/") and raw[1] in ("\\", "/"):
        return True
    # Reject NTFS alternate data streams (':' outside a Windows drive prefix like C:\ or C:/).
    if ":" in raw:
        if not (len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/") and ":" not in raw[2:]):
            return True
    return False


def _is_strict_abs_path(raw: str) -> bool:
    """Return True if raw is a safe absolute path (rejecting UNC and Windows drive-relative paths)."""
    if not raw or _has_unsafe_path_chars(raw):
        return False
    if os.name == "nt":
        return len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/")
    return raw.startswith("/")


def _home_from_env(env: Optional[Mapping[str, str]]) -> Optional[str]:
    """Resolve user home strictly from env (falling back to Path.home() only when env is None)."""
    environ = _resolve_env(env)
    for key in ("HOME", "USERPROFILE"):
        val = _env_str(environ, key)
        if val and _is_strict_abs_path(val):
            return val
    hd = _env_str(environ, "HOMEDRIVE")
    hp = _env_str(environ, "HOMEPATH")
    if hd and hp:
        combined = hd + hp
        if _is_strict_abs_path(combined):
            return combined
    if env is None:
        return str(Path.home())
    return None


def _expand_tilde_env(raw: str, home: Optional[str]) -> Optional[str]:
    if raw == "~":
        return home
    if raw.startswith("~/") or raw.startswith("~\\"):
        if home is None:
            return None
        rest = raw[2:]
        if rest.startswith(("/", "\\")):
            # Reject ~/// or ~//server/share which os.path.join would treat as root/UNC.
            return None
        return os.path.join(home, rest)
    if raw.startswith("~"):
        # Reject ~otheruser expansion.
        return None
    return raw


# ---------------------------------------------------------------------------
# Rollup directory resolution & identity
# ---------------------------------------------------------------------------


def resolve_rollup_dir_info(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Resolve rollup_dir and diagnostic metadata without touching the filesystem."""
    environ = _resolve_env(env)
    home = _home_from_env(env)
    explicit = _env_str(environ, "TOKEN_USAGE_ROLLUP_DIR")
    xdg_raw = _env_str(environ, "XDG_DATA_HOME")
    xdg_valid = bool(
        xdg_raw
        and not xdg_raw.startswith("~")
        and _is_strict_abs_path(xdg_raw)
    )

    if explicit is not None:
        if _has_unsafe_path_chars(explicit):
            return {
                "path": None,
                "is_default": False,
                "rollup_dir_env_active": True,
                "xdg_data_home_active": False,
                "error": "invalid_rollup_dir_env",
            }
        expanded = _expand_tilde_env(explicit, home)
        if expanded is None or not _is_strict_abs_path(expanded):
            return {
                "path": None,
                "is_default": False,
                "rollup_dir_env_active": True,
                "xdg_data_home_active": False,
                "error": "invalid_rollup_dir_env",
            }
        norm = os.path.abspath(expanded)
        # Reject filesystem root, $HOME, and /tmp itself.
        forbidden = {"/", "/tmp", "/private/tmp"}
        if norm == os.path.dirname(norm) or norm in forbidden:
            return {
                "path": None,
                "is_default": False,
                "rollup_dir_env_active": True,
                "xdg_data_home_active": False,
                "error": "forbidden_rollup_dir",
            }
        if home is not None:
            home_abs = os.path.normcase(os.path.abspath(home))
            if os.path.normcase(norm) == home_abs:
                return {
                    "path": None,
                    "is_default": False,
                    "rollup_dir_env_active": True,
                    "xdg_data_home_active": False,
                    "error": "forbidden_rollup_dir",
                }
        return {
            "path": Path(norm),
            "is_default": False,
            "rollup_dir_env_active": True,
            "xdg_data_home_active": False,
            "error": None,
        }

    if home is None:
        return {
            "path": None,
            "is_default": True,
            "rollup_dir_env_active": False,
            "xdg_data_home_active": False,
            "error": "missing_home",
        }

    home_abs_path = Path(os.path.abspath(home))
    if sys.platform == "darwin":
        base = home_abs_path / "Library" / "Application Support"
        xdg_active = False
    elif os.name == "nt":
        local_app = _env_str(environ, "LOCALAPPDATA")
        if local_app and _is_strict_abs_path(local_app):
            base = Path(os.path.abspath(local_app))
        else:
            base = home_abs_path / "AppData" / "Local"
        xdg_active = False
    else:
        if xdg_valid and xdg_raw is not None:
            base = Path(os.path.abspath(xdg_raw))
            xdg_active = True
        else:
            base = home_abs_path / ".local" / "share"
            xdg_active = False

    return {
        "path": base / "token-usage" / "rollups",
        "is_default": True,
        "rollup_dir_env_active": False,
        "xdg_data_home_active": xdg_active,
        "error": None,
    }


def get_rollup_dir(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Return the resolved rollup directory path, or None if unavailable/invalid."""
    return resolve_rollup_dir_info(env=env)["path"]


def canonicalize_root(root: Union[str, Path], env: Optional[Mapping[str, str]] = None) -> str:
    """Return a canonical profile root string for source_id hashing."""
    raw = str(root)
    home = _home_from_env(env)
    expanded = _expand_tilde_env(raw, home)
    if expanded is None:
        if env is None and not raw.startswith("~"):
            expanded = os.path.expanduser(raw)
        else:
            expanded = raw
    return os.path.normcase(os.path.realpath(expanded))


def default_agy_canonical_root(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Canonical identity root for the unified 3-surface default Antigravity profile."""
    home = _home_from_env(env)
    if home is None:
        return None
    base = os.path.normcase(os.path.realpath(os.path.join(home, ".gemini")))
    return base + "/__default_antigravity__"


# ---------------------------------------------------------------------------
# Storage hardening & platform helpers
# ---------------------------------------------------------------------------

_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_LINK_REPARSE_TAGS = frozenset({_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT})

_OVERFLOW_SYMLINK_EXACT = frozenset({"/tmp", "/var", "/var/tmp", "/var/run", "/home", "/usr"})


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    """Return True for POSIX symlinks and Windows symlinks / NTFS junctions.

    Specifically checks IO_REPARSE_TAG_SYMLINK and IO_REPARSE_TAG_MOUNT_POINT
    rather than blanket FILE_ATTRIBUTE_REPARSE_POINT so Windows OneDrive Cloud
    Files placeholders and AppExecLink shims continue to work.
    """
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_tag = getattr(st, "st_reparse_tag", 0)
    if reparse_tag:
        return reparse_tag in _LINK_REPARSE_TAGS
    return False


def _is_single_user_private_group(gid: int) -> bool:
    """Return True when gid is the current user's single-user User Private Group (e.g. alice:alice)."""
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


def is_safe_posix_mode(
    st: os.stat_result,
    *,
    allow_sticky_world: bool = False,
    allow_mac_admin: bool = False,
) -> bool:
    """Return True when a pre-existing POSIX file/dir is not world- or shared-group-writable.

    Plugin-created private directories and files still enforce strict 0700/0600 via
    _verify_private_dir_stat / _verify_private_file_stat.  This helper is for
    pre-existing ancestors, app roots, and CLI binaries where Linux umask 0002
    User Private Groups (0775 user:user) and macOS Homebrew (admin/wheel) are normal.
    """
    if not hasattr(os, "getuid"):
        return True
    mode = st.st_mode
    if allow_sticky_world and stat.S_ISDIR(mode) and (mode & stat.S_ISVTX):
        return True
    if (mode & 0o002) != 0:
        return False
    if (mode & 0o020) == 0:
        return True
    if st.st_uid == os.getuid() and _is_single_user_private_group(st.st_gid):
        return True
    if allow_mac_admin and sys.platform == "darwin" and grp is not None:
        try:
            if grp.getgrgid(st.st_gid).gr_name in ("admin", "wheel"):
                return True
        except KeyError:
            pass
    return False


def _get_unmapped_overflow_uid() -> Optional[int]:
    """On Linux, return kernel overflowuid if host UID 0 is unmapped in this user namespace."""
    if not hasattr(os, "getuid") or not sys.platform.startswith("linux"):
        return None
    try:
        uid_map = Path("/proc/self/uid_map").read_text(encoding="ascii")
    except OSError:
        return None
    root_mapped = False
    for line in uid_map.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                _ns_start, host_start, count = int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if host_start <= 0 < host_start + count:
                root_mapped = True
                break
    if root_mapped:
        return None
    overflow = 65534
    try:
        overflow = int(Path("/proc/sys/kernel/overflowuid").read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pass
    return overflow


def _is_overflow_symlink_allowed(anc: str) -> bool:
    """Restrict unmapped-userns overflowuid symlinks to fixed top-level OS paths."""
    if anc in _OVERFLOW_SYMLINK_EXACT:
        return True
    # Allow top-level /lib, /lib64, /lib32, /libx32 symlinks (no nested subpaths).
    return anc.startswith("/lib") and "/" not in anc[1:]


def _trusted_system_uids() -> Set[int]:
    """Return UIDs trusted for system ancestor directories (current uid, root, and userns overflowuid if host root unmapped)."""
    if not hasattr(os, "getuid"):
        return {0}
    uids: Set[int] = {os.getuid(), 0}
    overflow = _get_unmapped_overflow_uid()
    if overflow is not None:
        uids.add(overflow)
    return uids


def is_trusted_binary_owner(resolved_path: str, st: os.stat_result) -> bool:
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
    trusted = _trusted_system_uids()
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


def _verify_ancestors(target_abs: str) -> None:
    """Verify every existing ancestor directory of target_abs is safe."""
    ancestors: List[str] = []
    cur = os.path.dirname(target_abs)
    while cur:
        ancestors.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    ancestors.reverse()

    is_posix = hasattr(os, "getuid")
    trusted_uids = _trusted_system_uids() if is_posix else {0}
    overflow_uid = _get_unmapped_overflow_uid() if is_posix else None

    for anc in ancestors:
        try:
            st = os.lstat(anc)
        except FileNotFoundError:
            raise FileNotFoundError(anc) from None
        if is_posix:
            if stat.S_ISLNK(st.st_mode):
                # Allow root-owned OS symlinks (including when running as UID 0 in Docker/CI)
                # and fixed top-level OS symlinks under unmapped Linux user namespaces.
                is_trusted_os_link = st.st_uid == 0 or (
                    overflow_uid is not None
                    and st.st_uid == overflow_uid
                    and _is_overflow_symlink_allowed(anc)
                )
                if not is_trusted_os_link:
                    raise PermissionError(f"Unsafe symlink ancestor: {anc}")
                st = os.stat(anc)
            if not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"Ancestor is not a directory: {anc}")
            if st.st_uid not in trusted_uids:
                raise PermissionError(f"Ancestor owned by unexpected uid: {anc}")
            if not is_safe_posix_mode(st, allow_sticky_world=True):
                raise PermissionError(f"Ancestor is group/world-writable without sticky bit: {anc}")
        else:
            if _is_reparse_or_symlink(st):
                raise PermissionError(f"Unsafe reparse point in ancestor: {anc}")
            if not stat.S_ISDIR(st.st_mode):
                raise PermissionError(f"Ancestor is not a directory: {anc}")


def _verify_private_dir_stat(st: os.stat_result, path_desc: str) -> None:
    if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Not a private directory: {path_desc}")
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            raise PermissionError(f"Directory owned by another user: {path_desc}")
        if (st.st_mode & 0o077) != 0:
            raise PermissionError(f"Directory permissions too open: {path_desc}")


def _verify_private_file_stat(st: os.stat_result, path_desc: str) -> None:
    if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"Not a regular file: {path_desc}")
    if st.st_nlink != 1:
        raise PermissionError(f"File must have single link: {path_desc}")
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            raise PermissionError(f"File owned by another user: {path_desc}")
        if (st.st_mode & 0o077) != 0:
            raise PermissionError(f"File permissions too open: {path_desc}")


def _open_verified_dir(
    path: Path,
    *,
    check_managed_parent: bool = False,
) -> Tuple[Optional[int], os.stat_result]:
    """Verify rollup_dir (never resolving symlinks) and return (dir_fd_or_None, stat)."""
    abs_path = os.path.abspath(str(path))
    _verify_ancestors(abs_path)
    if check_managed_parent:
        parent_path = os.path.dirname(abs_path)
        pst = os.lstat(parent_path)
        _verify_private_dir_stat(pst, parent_path)

    if hasattr(os, "getuid"):
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        dir_fd = os.open(abs_path, flags)
        try:
            st = os.fstat(dir_fd)
            _verify_private_dir_stat(st, abs_path)
        except BaseException:
            os.close(dir_fd)
            raise
        return dir_fd, st

    st = os.lstat(abs_path)
    _verify_private_dir_stat(st, abs_path)
    return None, st


def _mkdir_private(path_str: str) -> None:
    """Create a directory at 0700 if absent without relaxing/fixing pre-existing bad modes."""
    try:
        os.mkdir(path_str, 0o700)
    except FileExistsError:
        return
    if hasattr(os, "chmod"):
        try:
            os.chmod(path_str, 0o700)
        except OSError:
            pass


def _ensure_os_base_dirs(os_base: str) -> None:
    """Verify all existing ancestors of os_base, then create missing components at 0o755."""
    missing: List[str] = []
    cur = os.path.abspath(os_base)
    while not os.path.lexists(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    # Verify every existing component up to and including `cur` before creating anything.
    _verify_ancestors(os.path.join(cur, "_"))
    for part in reversed(missing):
        try:
            os.mkdir(part, 0o755)
        except FileExistsError:
            pass
        _verify_ancestors(os.path.join(part, "_"))


def _ensure_rollup_dir(
    rollup_dir: Path,
    *,
    is_default_path: bool,
    create_archive: bool = False,
) -> Tuple[Optional[int], os.stat_result]:
    """Ensure rollup_dir exists with private 0700 permissions (write paths only)."""
    abs_rollup = os.path.abspath(str(rollup_dir))
    if is_default_path:
        managed_parent = os.path.dirname(abs_rollup)
        os_base = os.path.dirname(managed_parent)
        # Verify existing ancestors first, then create missing OS base dirs at 0755
        # (never chmod pre-existing OS base parents like ~/.local/share).
        _ensure_os_base_dirs(os_base)
        _verify_ancestors(managed_parent)
        _mkdir_private(managed_parent)
        _verify_private_dir_stat(os.lstat(managed_parent), managed_parent)
        _mkdir_private(abs_rollup)
    else:
        # Never chmod user-supplied parent directories; create leaf only if absent.
        _verify_ancestors(abs_rollup)
        _mkdir_private(abs_rollup)

    dir_fd, st = _open_verified_dir(rollup_dir, check_managed_parent=is_default_path)
    if create_archive:
        archive_abs = os.path.join(abs_rollup, "archive")
        try:
            _mkdir_private(archive_abs)
            _verify_private_dir_stat(os.lstat(archive_abs), archive_abs)
        except BaseException:
            if dir_fd is not None:
                os.close(dir_fd)
            raise
    return dir_fd, st


def _open_in_dir(
    dir_fd: Optional[int],
    dir_path: Path,
    name: str,
    flags: int,
    mode: int = 0o600,
) -> int:
    bin_flag = getattr(os, "O_BINARY", 0)
    if dir_fd is not None:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | bin_flag, mode, dir_fd=dir_fd)
    full = os.path.join(os.path.abspath(str(dir_path)), name)
    if not (flags & os.O_CREAT):
        st = os.lstat(full)
        if _is_reparse_or_symlink(st):
            raise PermissionError(f"Symlink/reparse rejected: {full}")
    elif os.path.lexists(full):
        st = os.lstat(full)
        if _is_reparse_or_symlink(st):
            raise PermissionError(f"Symlink/reparse rejected: {full}")
    return os.open(full, flags | bin_flag, mode)


class LockResult(enum.Enum):
    """Outcome of trying to take a state-directory lock; true only when acquired.

    BUSY means another process holds the lock, so retrying helps. UNAVAILABLE
    means the lock file can't be opened at all (for example, on a read-only
    file system), so it does not.
    """

    ACQUIRED = "acquired"
    BUSY = "busy"
    UNAVAILABLE = "unavailable"

    def __bool__(self) -> bool:
        return self is LockResult.ACQUIRED


def _open_or_create_lock(open_fn: Callable[[int], int]) -> int:
    """Open a lock file read-write, creating it if needed. open_fn(flags) opens it.

    Never open a lock with a bare O_CREAT: on macOS (APFS), several processes
    creating the same new file at once can get a spurious ENOENT. O_CREAT |
    O_EXCL is not affected; whoever loses that race opens the winner's file.
    Retry a few times because `prepare-uninstall --remove-state` can unlink a
    state-directory lock between the two steps.
    """
    for _ in range(5):
        try:
            return open_fn(os.O_RDWR)
        except FileNotFoundError:
            pass
        try:
            return open_fn(os.O_RDWR | os.O_CREAT | os.O_EXCL)
        except (FileExistsError, FileNotFoundError):
            pass
    return open_fn(os.O_RDWR)


def open_lock_file(path: Path) -> int:
    """Open or create the private lock file at path without following symlinks."""
    extra = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return _open_or_create_lock(lambda flags: os.open(str(path), flags | extra, 0o600))


def _write_all(fd: int, data: bytes) -> None:
    """Write all bytes in data to fd, retrying on short writes."""
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("Short write (0 bytes written)")
        written += n


def _unlink_in_dir(dir_fd: Optional[int], dir_path: Path, name: str) -> bool:
    """Unlink a regular file inside a verified dir with Windows PermissionError retries."""
    attempts = 12 if os.name == "nt" else 1
    delay = 0.05
    for attempt in range(attempts):
        try:
            if dir_fd is not None:
                os.unlink(name, dir_fd=dir_fd)
            else:
                os.unlink(os.path.join(os.path.abspath(str(dir_path)), name))
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if os.name == "nt" and attempt + 1 < attempts:
                time.sleep(delay)
                delay = min(delay * 1.5, 0.5)
                continue
            raise
    return False


def _replace_in_dir(dir_fd: Optional[int], dir_path: Path, src_name: str, dst_name: str) -> None:
    """Atomically replace dst_name with src_name inside a verified dir (with Windows retries)."""
    attempts = 12 if os.name == "nt" else 1
    delay = 0.05
    for attempt in range(attempts):
        try:
            if dir_fd is not None:
                os.replace(src_name, dst_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            else:
                base = os.path.abspath(str(dir_path))
                os.replace(os.path.join(base, src_name), os.path.join(base, dst_name))
            return
        except PermissionError:
            if os.name == "nt" and attempt + 1 < attempts:
                time.sleep(delay + (secrets.randbelow(20) / 1000.0))
                delay = min(delay * 1.5, 0.5)
                continue
            raise


def _fsync_file_path(path_str: str) -> None:
    """Reopen a closed file O_RDWR and fsync it (Windows-safe, avoids closed-fd EBADF)."""
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path_str, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir_fd(dir_fd: Optional[int]) -> None:
    if dir_fd is not None and hasattr(os, "fsync"):
        try:
            os.fsync(dir_fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# .host_id and source_id computation
# ---------------------------------------------------------------------------


def _read_host_id(dir_fd: Optional[int], rollup_dir: Path) -> Optional[str]:
    try:
        fd = _open_in_dir(
            dir_fd,
            rollup_dir,
            ".host_id",
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        _verify_private_file_stat(st, ".host_id")
        if st.st_size > 128:
            raise ValueError("Invalid .host_id size")
        raw = os.read(fd, 129).decode("ascii", errors="strict").strip()
    finally:
        os.close(fd)
    if not HOST_ID_RE.fullmatch(raw):
        raise ValueError("Invalid .host_id contents")
    return raw


def _get_or_create_host_id(dir_fd: Optional[int], rollup_dir: Path, *, create: bool) -> Optional[str]:
    existing = _read_host_id(dir_fd, rollup_dir)
    if existing is not None:
        return existing
    if not create:
        return None

    # Serialize first-time .host_id creation with a dedicated lock file and
    # publish atomically via os.replace so readers never see a 0-byte file or nlink > 1.
    with _publish_lock(dir_fd, rollup_dir, "host", "0" * 16):
        existing = _read_host_id(dir_fd, rollup_dir)
        if existing is not None:
            return existing
        salt = secrets.token_hex(16)
        tmp_name = f".host_id.{secrets.token_hex(8)}.tmp"
        fd = _open_in_dir(
            dir_fd,
            rollup_dir,
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            _write_all(fd, (salt + "\n").encode("ascii"))
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            try:
                _unlink_in_dir(dir_fd, rollup_dir, tmp_name)
            except OSError:
                pass
            raise
        os.close(fd)
        try:
            _replace_in_dir(dir_fd, rollup_dir, tmp_name, ".host_id")
            _fsync_dir_fd(dir_fd)
        except BaseException:
            try:
                _unlink_in_dir(dir_fd, rollup_dir, tmp_name)
            except OSError:
                pass
            raise
        return salt


def compute_source_id(
    rollup_dir: Optional[Path],
    canonical_root: str,
    env: Optional[Mapping[str, str]] = None,
    *,
    create: bool = False,
) -> str:
    """Return 16-char lowercase hex source_id.

    With create=False, return '' if .host_id is missing or can't be read; see
    host_id_warning() for the latter.
    """
    info = resolve_rollup_dir_info(env=env)
    target_dir = rollup_dir if rollup_dir is not None else info["path"]
    if target_dir is None or not canonical_root:
        return ""
    is_default = bool(info["is_default"] and info["path"] == target_dir)

    dir_fd: Optional[int] = None
    try:
        if create:
            dir_fd, _ = _ensure_rollup_dir(target_dir, is_default_path=is_default)
        else:
            if not os.path.lexists(str(target_dir)):
                return ""
            dir_fd, _ = _open_verified_dir(target_dir, check_managed_parent=is_default)
        salt = _get_or_create_host_id(dir_fd, target_dir, create=create)
    except (OSError, ValueError):
        if create:
            raise
        return ""
    finally:
        if dir_fd is not None:
            os.close(dir_fd)

    if not salt:
        return ""
    payload = f"{salt}\0{canonical_root}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Cross-process publication lock (never unlinked)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _publish_lock(
    dir_fd: Optional[int],
    rollup_dir: Path,
    harness: str,
    source_id: str,
    timeout: float = LOCK_TIMEOUT_SECONDS,
) -> Iterator[None]:
    lock_name = f".{harness}.{source_id}.publish.lock"
    with _exclusive_lock(dir_fd, rollup_dir, lock_name, timeout):
        yield


@contextlib.contextmanager
def _exclusive_lock(
    dir_fd: Optional[int],
    lock_dir: Path,
    lock_name: str,
    timeout: float = LOCK_TIMEOUT_SECONDS,
) -> Iterator[None]:
    """Hold lock_dir/lock_name, waiting up to timeout seconds for it."""
    fd = _open_or_create_lock(lambda flags: _open_in_dir(dir_fd, lock_dir, lock_name, flags, 0o600))
    locked = False
    try:
        st = os.fstat(fd)
        _verify_private_file_stat(st, lock_name)

        deadline = time.monotonic() + max(0.1, timeout)
        delay = 0.02
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock {lock_name}") from None
                time.sleep(delay + (secrets.randbelow(25) / 1000.0))
                delay = min(delay * 1.5, 0.15)
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            _write_all(fd, b"\0")
        yield
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


# ---------------------------------------------------------------------------
# Hardened SQLite reader helpers
# ---------------------------------------------------------------------------


def _read_exact(fd: int, size: int) -> bytes:
    chunks: List[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_bounded_rest(fd: int, initial: bytes, max_bytes: int) -> Optional[bytes]:
    chunks: List[bytes] = [initial]
    total = len(initial)
    while total <= max_bytes:
        chunk = os.read(fd, min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total > max_bytes:
        return None
    return b"".join(chunks)


def _authorizer(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
    if action == _SQLITE_SELECT:
        return _SQLITE_OK
    if action == _SQLITE_READ and arg1 in _ALLOWED_READ_TABLES:
        return _SQLITE_OK
    return _SQLITE_DENY


def _open_hardened_sqlite(
    fd: int,
    header: bytes,
    full_path: str,
    orig_st: os.stat_result,
    per_file_deadline: float,
) -> Tuple[Optional[sqlite3.Connection], Optional[str], List[bool]]:
    """Open a validated SQLite rollup in hardened read-only mode.

    Returns (connection, error_reason, timed_out_flag_ref).
    """
    timed_out = [False]
    con: Optional[sqlite3.Connection] = None
    try:
        if hasattr(sqlite3.Connection, "deserialize"):
            buf = _read_bounded_rest(fd, header, MAX_FILE_BYTES)
            if buf is None:
                return None, "too_large", timed_out
            con = sqlite3.connect(":memory:")
            con.deserialize(buf)
        else:  # pragma: no cover - Python 3.9-3.10 fallback
            pre = os.lstat(full_path)
            if _is_reparse_or_symlink(pre) or (pre.st_dev, pre.st_ino) != (orig_st.st_dev, orig_st.st_ino):
                return None, "unreadable", timed_out
            uri = Path(os.path.abspath(full_path)).as_uri() + "?mode=ro&immutable=1"
            con = sqlite3.connect(uri, uri=True)
            post = os.lstat(full_path)
            if _is_reparse_or_symlink(post) or (post.st_dev, post.st_ino) != (orig_st.st_dev, orig_st.st_ino):
                con.close()
                return None, "unreadable", timed_out

        # Execute the 4 read-only PRAGMAs BEFORE installing the authorizer.
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA trusted_schema = OFF")
        con.execute("PRAGMA cell_size_check = ON")
        con.execute("PRAGMA mmap_size = 0")

        steps = [0]

        def _progress() -> int:
            steps[0] += PROGRESS_STEPS_INTERVAL
            if steps[0] > MAX_VM_STEPS or time.monotonic() > per_file_deadline:
                timed_out[0] = True
                return 1
            return 0

        con.set_progress_handler(_progress, PROGRESS_STEPS_INTERVAL)
        con.set_authorizer(_authorizer)
        return con, None, timed_out
    except (sqlite3.Error, OSError, ValueError):
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        return None, ("timeout" if timed_out[0] else "unreadable"), timed_out


def _verify_exact_schema(con: sqlite3.Connection) -> bool:
    rows = con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master LIMIT 10").fetchall()
    if len(rows) != 2:
        return False
    seen: Dict[str, str] = {}
    for row in rows:
        if len(row) != 4:
            return False
        typ, name, tbl_name, sql = row
        if typ != "table" or not isinstance(name, str) or tbl_name != name or not isinstance(sql, str):
            return False
        seen[name] = " ".join(sql.split())
    return seen.get("meta") == META_DDL and seen.get("buckets") == BUCKETS_DDL


def _parse_nonneg_int_str(raw: str, upper: int) -> Optional[int]:
    if type(raw) is not str or not raw or not raw.isascii() or not raw.isdigit():
        return None
    if len(raw) > 1 and raw[0] == "0":
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    if val < 0 or val > upper:
        return None
    return val


def _parse_meta(
    con: sqlite3.Connection,
    expected_harness: str,
    expected_source_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Read and strictly validate the meta table.

    Returns (parsed_meta_dict, error_reason, version_skew).
    """
    rows = con.execute("SELECT key, value FROM meta LIMIT 33").fetchall()
    if len(rows) > MAX_META_ROWS:
        return None, "unreadable", None

    raw_meta: Dict[str, str] = {}
    for row in rows:
        if len(row) != 2:
            return None, "unreadable", None
        k, v = row
        if type(k) is not str or type(v) is not str:
            return None, "unreadable", None
        if not k or len(k) > MAX_META_STR_LEN or len(v) > MAX_META_STR_LEN:
            return None, "unreadable", None
        if DISALLOWED_CHARS_RE.search(k) or DISALLOWED_CHARS_RE.search(v):
            return None, "unreadable", None
        raw_meta[k] = v

    fv = raw_meta.get("format_version")
    fv_int = _parse_nonneg_int_str(fv, 10**9) if isinstance(fv, str) else None
    if fv_int is None:
        return None, "unreadable", None
    if fv != FORMAT_VERSION:
        skew = "newer" if fv_int > int(FORMAT_VERSION) else "older"
        return None, "incompatible", skew

    if raw_meta.get("harness") != expected_harness or expected_harness not in HARNESS_LABELS:
        return None, "unreadable", None
    if raw_meta.get("source_id") != expected_source_id:
        return None, "unreadable", None

    plugin_version = raw_meta.get("plugin_version", "")
    if not PLUGIN_VERSION_RE.fullmatch(plugin_version):
        return None, "unreadable", None

    generated_at = raw_meta.get("generated_at", "")
    verified_at = raw_meta.get("verified_at", "")
    if _parse_iso_utc(generated_at) is None or _parse_iso_utc(verified_at) is None:
        return None, "unreadable", None

    source_watermark = raw_meta.get("source_watermark", "")
    if not WATERMARK_RE.fullmatch(source_watermark):
        return None, "unreadable", None

    source_seq_str = raw_meta.get("source_seq", "")
    source_seq = _parse_nonneg_int_str(source_seq_str, 10**24)
    if source_seq is None:
        return None, "unreadable", None

    pricing_catalog_version = raw_meta.get("pricing_catalog_version", "")
    pricing_fingerprint = raw_meta.get("pricing_fingerprint", "")
    if not CATALOG_STR_RE.fullmatch(pricing_catalog_version):
        return None, "unreadable", None
    if not CATALOG_STR_RE.fullmatch(pricing_fingerprint):
        return None, "unreadable", None

    first_activity = raw_meta.get("first_activity")
    last_activity = raw_meta.get("last_activity")
    if first_activity is None or last_activity is None:
        return None, "unreadable", None
    if first_activity == "" or last_activity == "":
        if first_activity != "" or last_activity != "":
            return None, "unreadable", None
    else:
        if not (_is_quarter_iso_utc(first_activity) and _is_quarter_iso_utc(last_activity)):
            return None, "unreadable", None
        if first_activity > last_activity:
            return None, "unreadable", None

    profile_label = raw_meta.get("profile_label", "")
    if profile_label and (profile_label != profile_label.strip() or not PROFILE_LABEL_RE.fullmatch(profile_label)):
        return None, "unreadable", None

    host_label = raw_meta.get("host_label", "")
    if host_label and (host_label != host_label.strip() or not PROFILE_LABEL_RE.fullmatch(host_label)):
        return None, "unreadable", None

    # Atomic 7-key archive group: all 7 present together or all 7 absent.
    present_archive = [k for k in ARCHIVE_META_KEYS if k in raw_meta]
    if len(present_archive) not in (0, len(ARCHIVE_META_KEYS)):
        return None, "unreadable", None

    archive: Optional[Dict[str, Any]] = None
    if len(present_archive) == len(ARCHIVE_META_KEYS):
        ab = raw_meta["archived_before"]
        if _parse_date_utc(ab) is None:
            return None, "unreadable", None
        att = _parse_nonneg_int_str(raw_meta["archived_total_tokens"], MAX_TOTAL_TOKENS)
        aot = _parse_nonneg_int_str(raw_meta["archived_output_tokens"], MAX_TOTAL_TOKENS)
        ac = _parse_nonneg_int_str(raw_meta["archived_calls"], MAX_TOTAL_CALLS)
        apc = _parse_nonneg_int_str(raw_meta["archived_priced_calls"], MAX_TOTAL_CALLS)
        asess = _parse_nonneg_int_str(raw_meta["archived_sessions"], MAX_ARCHIVED_SESSIONS)
        if None in (att, aot, ac, apc, asess):
            return None, "unreadable", None
        assert att is not None and aot is not None and ac is not None and apc is not None and asess is not None
        if aot > att or apc > ac:
            return None, "unreadable", None
        try:
            acost = float(raw_meta["archived_cost_usd"])
        except ValueError:
            return None, "unreadable", None
        if not math.isfinite(acost) or acost < 0.0 or acost > MAX_TOTAL_COST:
            return None, "unreadable", None
        if apc == 0 and acost != 0.0:
            return None, "unreadable", None
        archive = {
            "archived_before": ab,
            "archived_total_tokens": att,
            "archived_output_tokens": aot,
            "archived_calls": ac,
            "archived_priced_calls": apc,
            "archived_sessions": asess,
            "archived_cost_usd": acost,
        }

    return (
        {
            "format_version": fv,
            "harness": expected_harness,
            "source_id": expected_source_id,
            "plugin_version": plugin_version,
            "generated_at": generated_at,
            "verified_at": verified_at,
            "source_watermark": source_watermark,
            "source_seq": source_seq,
            "first_activity": first_activity,
            "last_activity": last_activity,
            "pricing_catalog_version": pricing_catalog_version,
            "pricing_fingerprint": pricing_fingerprint,
            "profile_label": profile_label,
            "host_label": host_label,
            "archive": archive,
        },
        None,
        None,
    )


def _infer_read_granularity(since_bucket: Optional[str], until_bucket: Optional[str]) -> str:
    if since_bucket is None or until_bucket is None:
        return "1d"
    try:
        span_hours = (bucket_15m_to_datetime(until_bucket) - bucket_15m_to_datetime(since_bucket)).total_seconds() / 3600.0
    except (ValueError, IndexError):
        return "1d"
    if span_hours <= 24.0:
        return "15m"
    if span_hours <= 7.0 * 24.0:
        return "1h"
    if span_hours <= 35.0 * 24.0:
        return "6h"
    return "1d"


def _error_source(
    harness: str,
    source_id: str,
    reason: str,
    *,
    version_skew: Optional[str] = None,
    is_own: bool = False,
) -> Dict[str, Any]:
    return {
        "source_id": source_id,
        "harness": harness,
        "harness_label": HARNESS_LABELS[harness],
        "profile_label": "",
        "host_label": "",
        "is_own": is_own,
        "available": False,
        "reason": reason,
        "version_skew": version_skew,
        "generated_at": None,
        "verified_at": None,
        "plugin_version": None,
        "first_activity": "",
        "last_activity": "",
        "archive": None,
        "active_totals": None,
        "daily": {},
        "buckets_15m": {},
        "buckets_1h": {},
    }


def _read_single_peer(
    dir_fd: Optional[int],
    rollup_dir: Path,
    filename: str,
    harness: str,
    source_id: str,
    *,
    since_bucket: Optional[str],
    until_bucket: Optional[str],
    granularity: str,
    now_dt: datetime,
    global_deadline: float,
    peer_cache: Optional[Dict[str, Dict[str, Any]]],
) -> Dict[str, Any]:
    is_unbounded = since_bucket is None and until_bucket is None
    can_use_cache = is_unbounded and granularity == "1d"
    cache_key = f"{os.path.abspath(str(rollup_dir))}/{filename}"
    full_path = os.path.join(os.path.abspath(str(rollup_dir)), filename)

    fd: Optional[int] = None
    con: Optional[sqlite3.Connection] = None
    timed_out = [False]
    try:
        try:
            fd = _open_in_dir(
                dir_fd,
                rollup_dir,
                filename,
                os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
            )
        except OSError:
            return _error_source(harness, source_id, "unreadable")

        st = os.fstat(fd)
        try:
            _verify_private_file_stat(st, filename)
        except PermissionError:
            return _error_source(harness, source_id, "unreadable")

        if st.st_size > MAX_FILE_BYTES:
            return _error_source(harness, source_id, "too_large")
        if st.st_size < MIN_FILE_BYTES:
            return _error_source(harness, source_id, "unreadable")

        header = _read_exact(fd, 100)
        if len(header) != 100 or header[:16] != SQLITE_HEADER_MAGIC or header[18:20] != SQLITE_ROLLBACK_VERSION:
            return _error_source(harness, source_id, "unreadable")

        stat_sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        if can_use_cache and peer_cache is not None:
            cached = peer_cache.get(cache_key)
            if cached is not None and cached.get("stat_sig") == stat_sig:
                return dict(cached["data"])

        per_file_deadline = min(global_deadline, time.monotonic() + PER_FILE_TIMEOUT_SECONDS)
        con, open_err, timed_out = _open_hardened_sqlite(fd, header, full_path, st, per_file_deadline)
        if open_err is not None or con is None:
            return _error_source(harness, source_id, open_err or "unreadable")

        if not _verify_exact_schema(con):
            return _error_source(harness, source_id, "unreadable")

        meta, meta_err, version_skew = _parse_meta(con, harness, source_id)
        if meta_err is not None or meta is None:
            return _error_source(harness, source_id, meta_err or "unreadable", version_skew=version_skew)

        # meta-only cache revalidation on unbounded 1d queries: verified_at refresh does not rescan buckets.
        # Do not include source_seq here because atomic verified_at refreshes bump source_seq.
        meta_sig = (
            meta["source_watermark"],
            meta["generated_at"],
            meta["profile_label"],
            meta["host_label"],
            meta["pricing_fingerprint"],
        )
        if can_use_cache and peer_cache is not None:
            cached = peer_cache.get(cache_key)
            if (
                cached is not None
                and cached.get("meta_sig") == meta_sig
                and meta["source_seq"] >= int(cached.get("source_seq", 0))
            ):
                cached["stat_sig"] = stat_sig
                cached["source_seq"] = meta["source_seq"]
                updated = dict(cached["data"])
                updated["verified_at"] = meta["verified_at"]
                updated["source_seq"] = meta["source_seq"]
                cached["data"] = updated
                return dict(updated)

        # Query buckets with zero SQL functions (SQLITE_FUNCTION is denied by authorizer).
        if since_bucket is not None and until_bucket is not None:
            sql = (
                "SELECT bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd "
                "FROM buckets WHERE bucket >= ? AND bucket <= ? LIMIT 500001"
            )
            params: Tuple[Any, ...] = (since_bucket, until_bucket)
        elif since_bucket is not None:
            sql = (
                "SELECT bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd "
                "FROM buckets WHERE bucket >= ? LIMIT 500001"
            )
            params = (since_bucket,)
        elif until_bucket is not None:
            sql = (
                "SELECT bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd "
                "FROM buckets WHERE bucket <= ? LIMIT 500001"
            )
            params = (until_bucket,)
        else:
            sql = (
                "SELECT bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd "
                "FROM buckets LIMIT 500001"
            )
            params = ()

        max_bucket_str = floor_bucket_15m(now_dt + timedelta(hours=24))
        collect_15m = granularity in ("15m", "1h")
        collect_1h = granularity == "6h"

        cur = con.execute(sql, params)
        row_count = 0
        last_b: Optional[str] = None
        last_sn: Optional[int] = None
        last_day: Optional[str] = None
        last_h1: Optional[str] = None

        tot_tokens = 0
        tot_output = 0
        tot_calls = 0
        tot_priced = 0
        tot_cost = 0.0
        seen_sessions: Set[int] = set()

        daily: Dict[str, List[Any]] = {}
        day_sessions: Set[int] = set()
        buckets_15m: Dict[str, List[Any]] = {}
        buckets_1h: Dict[str, List[Any]] = {}

        _int = int
        _float = float
        _isfinite = math.isfinite
        _max_rows = MAX_ACTIVE_ROWS
        _max_t = MAX_TOKENS_PER_ROW
        _max_c = MAX_CALLS_PER_ROW
        _max_u = MAX_COST_PER_ROW
        _validate_b = _validate_bucket_15m
        seen_add = seen_sessions.add
        day_add = day_sessions.add
        daily_get = daily.get
        b15_get = buckets_15m.get
        b1h_get = buckets_1h.get

        while True:
            batch = cur.fetchmany(4096)
            if not batch:
                break
            for b, sn, tt, ot, cl, pc, cu in batch:
                row_count += 1
                if row_count > _max_rows:
                    return _error_source(harness, source_id, "too_large")
                if b != last_b:
                    if not _validate_b(b, max_bucket_str):
                        return _error_source(harness, source_id, "unreadable")
                    if last_b is not None and b < last_b:
                        return _error_source(harness, source_id, "unreadable")
                    last_b = b
                    last_sn = None
                    day = b[:10]
                    if day != last_day:
                        if last_day is not None:
                            daily[last_day][5] = len(day_sessions)
                            day_sessions.clear()
                        last_day = day
                    if collect_1h:
                        last_h1 = b[:13] + ":00"
                if (
                    type(sn) is not _int
                    or sn < 1
                    or (last_sn is not None and sn <= last_sn)
                    or type(tt) is not _int
                    or type(ot) is not _int
                    or ot < 0
                    or tt < ot
                    or tt > _max_t
                    or type(cl) is not _int
                    or type(pc) is not _int
                    or pc < 0
                    or cl < pc
                    or cl > _max_c
                ):
                    return _error_source(harness, source_id, "unreadable")
                last_sn = sn
                t_cu = type(cu)
                if t_cu is _float:
                    cu_f = cu
                elif t_cu is _int:
                    cu_f = _float(cu)
                else:
                    return _error_source(harness, source_id, "unreadable")
                if not _isfinite(cu_f) or cu_f < 0.0 or cu_f > _max_u:
                    return _error_source(harness, source_id, "unreadable")
                if pc == 0 and cu_f != 0.0:
                    return _error_source(harness, source_id, "unreadable")

                tot_tokens += tt
                tot_output += ot
                tot_calls += cl
                tot_priced += pc
                tot_cost += cu_f
                seen_add(sn)
                day_add(sn)

                d_acc = daily_get(last_day)  # type: ignore[arg-type]
                if d_acc is None:
                    daily[last_day] = [tt, ot, cl, pc, cu_f, 0]  # type: ignore[index]
                else:
                    d_acc[0] += tt
                    d_acc[1] += ot
                    d_acc[2] += cl
                    d_acc[3] += pc
                    d_acc[4] += cu_f

                if collect_15m:
                    b_acc = b15_get(b)
                    if b_acc is None:
                        buckets_15m[b] = [tt, ot, cl, pc, cu_f, 1]
                    else:
                        b_acc[0] += tt
                        b_acc[1] += ot
                        b_acc[2] += cl
                        b_acc[3] += pc
                        b_acc[4] += cu_f
                        b_acc[5] += 1
                elif collect_1h:
                    h_acc = b1h_get(last_h1)  # type: ignore[arg-type]
                    if h_acc is None:
                        buckets_1h[last_h1] = [tt, ot, cl, pc, cu_f]  # type: ignore[index]
                    else:
                        h_acc[0] += tt
                        h_acc[1] += ot
                        h_acc[2] += cl
                        h_acc[3] += pc
                        h_acc[4] += cu_f

        if last_day is not None:
            daily[last_day][5] = len(day_sessions)

        archive = meta["archive"]
        arch_tokens = archive["archived_total_tokens"] if archive else 0
        arch_calls = archive["archived_calls"] if archive else 0
        arch_cost = archive["archived_cost_usd"] if archive else 0.0

        # Post-scan sum bounds check (active alone and active + archived).
        if (
            tot_tokens > MAX_TOTAL_TOKENS
            or tot_calls > MAX_TOTAL_CALLS
            or not math.isfinite(tot_cost)
            or tot_cost > MAX_TOTAL_COST
            or (tot_tokens + arch_tokens) > MAX_TOTAL_TOKENS
            or (tot_calls + arch_calls) > MAX_TOTAL_CALLS
            or not math.isfinite(tot_cost + arch_cost)
            or (tot_cost + arch_cost) > MAX_TOTAL_COST
        ):
            return _error_source(harness, source_id, "unreadable")

        # Empty-history consistency rule.
        if meta["first_activity"] == "":
            if row_count != 0 or arch_tokens != 0:
                return _error_source(harness, source_id, "unreadable")
        elif is_unbounded and row_count == 0 and arch_tokens == 0:
            return _error_source(harness, source_id, "unreadable")

        record: Dict[str, Any] = {
            "source_id": source_id,
            "harness": harness,
            "harness_label": HARNESS_LABELS[harness],
            "profile_label": meta["profile_label"],
            "host_label": meta["host_label"],
            "is_own": False,
            "available": True,
            "reason": None,
            "version_skew": None,
            "generated_at": meta["generated_at"],
            "verified_at": meta["verified_at"],
            "plugin_version": meta["plugin_version"],
            "first_activity": meta["first_activity"],
            "last_activity": meta["last_activity"],
            "source_watermark": meta["source_watermark"],
            "source_seq": meta["source_seq"],
            "pricing_catalog_version": meta["pricing_catalog_version"],
            "archive": archive,
            "active_totals": {
                "total_tokens": tot_tokens,
                "output_tokens": tot_output,
                "calls": tot_calls,
                "priced_calls": tot_priced,
                "sessions": len(seen_sessions),
                "cost_usd": tot_cost,
            },
            "daily": daily,
            "buckets_15m": buckets_15m,
            "buckets_1h": buckets_1h,
        }

        if can_use_cache and peer_cache is not None:
            if len(peer_cache) >= MAX_PEER_CACHE_ENTRIES and cache_key not in peer_cache:
                # Evict oldest entry to stay bounded.
                peer_cache.pop(next(iter(peer_cache)), None)
            peer_cache[cache_key] = {
                "stat_sig": stat_sig,
                "meta_sig": meta_sig,
                "source_seq": meta["source_seq"],
                "data": dict(record),
            }
        return record
    except sqlite3.OperationalError:
        return _error_source(harness, source_id, "timeout" if timed_out[0] else "unreadable")
    except (sqlite3.Error, OSError, ValueError):
        return _error_source(harness, source_id, "timeout" if timed_out[0] else "unreadable")
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_own_valid_meta(
    dir_fd: Optional[int],
    rollup_dir: Path,
    filename: str,
    harness: str,
    source_id: str,
    *,
    meta_cache: Optional[Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Read and validate meta of our own on-disk rollup file, or return None if absent/invalid."""
    full_path = os.path.join(os.path.abspath(str(rollup_dir)), filename)
    fd: Optional[int] = None
    con: Optional[sqlite3.Connection] = None
    try:
        fd = _open_in_dir(
            dir_fd,
            rollup_dir,
            filename,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
        )
        st = os.fstat(fd)
        _verify_private_file_stat(st, filename)
        if st.st_size < MIN_FILE_BYTES or st.st_size > MAX_FILE_BYTES:
            return None
        header = _read_exact(fd, 100)
        if len(header) != 100 or header[:16] != SQLITE_HEADER_MAGIC or header[18:20] != SQLITE_ROLLBACK_VERSION:
            return None
        stat_sig = (st.st_ino, st.st_size, st.st_mtime_ns)
        if meta_cache is not None:
            cached = meta_cache.get(full_path)
            if cached is not None and cached[0] == stat_sig:
                return dict(cached[1])
        con, open_err, _ = _open_hardened_sqlite(fd, header, full_path, st, time.monotonic() + 2.0)
        if open_err is not None or con is None:
            return None
        if not _verify_exact_schema(con):
            return None
        meta, meta_err, _ = _parse_meta(con, harness, source_id)
        if meta_err is not None:
            return None
        if meta_cache is not None and meta is not None:
            if len(meta_cache) >= 16 and full_path not in meta_cache:
                meta_cache.pop(next(iter(meta_cache)), None)
            meta_cache[full_path] = (stat_sig, dict(meta))
        return meta
    except (OSError, sqlite3.Error, ValueError):
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def read_own_rollup_meta(
    harness: str,
    canonical_root: str,
    env: Optional[Mapping[str, str]] = None,
    *,
    meta_cache: Optional[Dict[str, Tuple[Tuple[int, int, int], Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    """Read-only lookup of own profile's on-disk rollup meta (never creates dirs or .host_id)."""
    validate_harness(harness)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    if rollup_dir is None or not os.path.lexists(str(rollup_dir)):
        return None
    source_id = compute_source_id(rollup_dir, canonical_root, env=env, create=False)
    if not source_id:
        return None
    filename = f"{harness}.{source_id}.sqlite3"
    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        return _read_own_valid_meta(dir_fd, rollup_dir, filename, harness, source_id, meta_cache=meta_cache)
    except OSError:
        return None
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def read_rollups(
    env: Optional[Mapping[str, str]] = None,
    since_bucket: Optional[str] = None,
    until_bucket: Optional[str] = None,
    exclude_source_ids: Iterable[Union[str, Tuple[str, str]]] = (),
    peer_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    *,
    granularity: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Scan rollup_dir and read peer rollups safely without creating any directories."""
    now_dt = _as_utc(now)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    base_result: Dict[str, Any] = {
        "sources": [],
        "rollup_dir": str(rollup_dir) if rollup_dir is not None else None,
        "xdg_data_home_active": info["xdg_data_home_active"],
        "rollup_dir_env_active": info["rollup_dir_env_active"],
        "dir_error": info["error"],
        "warning": None,
    }
    if rollup_dir is None:
        return base_result
    if not os.path.lexists(str(rollup_dir)):
        if peer_cache is not None:
            peer_cache.clear()
        return base_result

    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
    except OSError:
        base_result["dir_error"] = "unreadable"
        return base_result

    eff_granularity = granularity or _infer_read_granularity(since_bucket, until_bucket)
    exclude_ids: Set[str] = set()
    exclude_pairs: Set[Tuple[str, str]] = set()
    for item in exclude_source_ids:
        if isinstance(item, tuple) and len(item) == 2:
            exclude_pairs.add((str(item[0]), str(item[1])))
        elif isinstance(item, str) and item:
            exclude_ids.add(item)

    try:
        names = sorted(os.listdir(dir_fd if dir_fd is not None else str(rollup_dir)))
        abs_dir = os.path.abspath(str(rollup_dir))
        present_cache_keys: Set[str] = set()

        candidates: List[Tuple[str, str, str]] = []
        per_harness_counts: Dict[str, int] = {h: 0 for h in HARNESS_ORDER}
        skipped_for_cap = False

        for name in names:
            if name.startswith("."):
                continue
            m = ACTIVE_FILENAME_RE.fullmatch(name)
            if not m:
                continue
            harness, sid = m.group(1), m.group(2)
            present_cache_keys.add(f"{abs_dir}/{name}")
            if sid in exclude_ids or (harness, sid) in exclude_pairs:
                continue
            if len(candidates) >= MAX_ROLLUP_FILES or per_harness_counts[harness] >= MAX_FILES_PER_HARNESS:
                skipped_for_cap = True
                continue
            per_harness_counts[harness] += 1
            candidates.append((name, harness, sid))

        # Evict disappeared files from peer_cache on every scan.
        if peer_cache is not None:
            stale_keys = [k for k in list(peer_cache.keys()) if k not in present_cache_keys]
            for k in stale_keys:
                peer_cache.pop(k, None)

        global_deadline = time.monotonic() + TOTAL_READ_BUDGET_SECONDS
        sources: List[Dict[str, Any]] = []
        for name, harness, sid in candidates:
            if time.monotonic() >= global_deadline:
                sources.append(_error_source(harness, sid, "timeout"))
                continue
            sources.append(
                _read_single_peer(
                    dir_fd,
                    rollup_dir,
                    name,
                    harness,
                    sid,
                    since_bucket=since_bucket,
                    until_bucket=until_bucket,
                    granularity=eff_granularity,
                    now_dt=now_dt,
                    global_deadline=global_deadline,
                    peer_cache=peer_cache,
                )
            )

        base_result["sources"] = sources
        if skipped_for_cap:
            base_result["warning"] = (
                f"Skipped excess rollup files (limit: {MAX_ROLLUP_FILES} total, "
                f"{MAX_FILES_PER_HARNESS} per harness)."
            )
        return base_result
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def count_harness_profiles(harness: str, env: Optional[Mapping[str, str]] = None) -> int:
    """Lightweight read-only count of active rollup files for one harness (never creates dirs)."""
    validate_harness(harness)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    if rollup_dir is None or not os.path.lexists(str(rollup_dir)):
        return 0
    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        names = os.listdir(dir_fd if dir_fd is not None else str(rollup_dir))
    except OSError:
        return 0
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    count = 0
    for name in names:
        m = ACTIVE_FILENAME_RE.fullmatch(name)
        if m and m.group(1) == harness:
            count += 1
    return count


def list_rollups(
    env: Optional[Mapping[str, str]] = None,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read-only inventory of rollup_dir and archive/ counts for the admin CLI."""
    now_dt = _as_utc(now)
    res = read_rollups(env=env, now=now_dt)
    rollup_dir_str = res.get("rollup_dir")
    archive_count = 0
    archive_by_source: Dict[str, int] = {}
    if rollup_dir_str and not res.get("dir_error"):
        arch_dir = Path(rollup_dir_str) / "archive"
        if os.path.lexists(str(arch_dir)):
            arch_fd: Optional[int] = None
            try:
                arch_fd, _ = _open_verified_dir(arch_dir, check_managed_parent=False)
                for name in os.listdir(arch_fd if arch_fd is not None else str(arch_dir)):
                    m = ARCHIVE_FILENAME_RE.fullmatch(name)
                    if m:
                        archive_count += 1
                        key = f"{m.group(1)}.{m.group(2)}"
                        archive_by_source[key] = archive_by_source.get(key, 0) + 1
            except OSError:
                pass
            finally:
                if arch_fd is not None:
                    os.close(arch_fd)
    res["archive_count"] = archive_count
    res["archive_by_source"] = archive_by_source
    return res


# ---------------------------------------------------------------------------
# Writer, sticky 500k archival rollover & revocation/delete
# ---------------------------------------------------------------------------


def _cleanup_stale_tmps(
    dir_fd: Optional[int],
    dir_path: Path,
    prefix: str,
    *,
    min_age_seconds: float,
) -> int:
    removed = 0
    cutoff = time.time() - min_age_seconds
    try:
        names = os.listdir(dir_fd if dir_fd is not None else str(dir_path))
    except OSError:
        return 0
    for name in names:
        if not name.startswith(prefix) or ".tmp" not in name:
            continue
        try:
            st = (
                os.lstat(name, dir_fd=dir_fd)
                if dir_fd is not None
                else os.lstat(os.path.join(os.path.abspath(str(dir_path)), name))
            )
            if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                continue
            if min_age_seconds <= 0 or st.st_mtime < cutoff:
                if _unlink_in_dir(dir_fd, dir_path, name):
                    removed += 1
        except OSError:
            continue
    return removed


def _write_format1_db(
    dir_fd: Optional[int],
    target_dir: Path,
    tmp_prefix: str,
    meta_items: Mapping[str, str],
    bucket_rows: Sequence[Tuple[str, Any, int, int, int, int, float]],
) -> Tuple[str, int]:
    """Write a Format 1 SQLite DB into a private temp file (zero sidecars) and fsync it.

    Returns (tmp_filename, size_bytes). Caller owns cleanup on error.
    """
    tmp_name = f"{tmp_prefix}.{secrets.token_hex(8)}.tmp"
    tmp_path = os.path.join(os.path.abspath(str(target_dir)), tmp_name)

    # Pre-create temp file with O_EXCL | O_NOFOLLOW | 0600 before sqlite3 touches it.
    fd = _open_in_dir(dir_fd, target_dir, tmp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

    # Fresh random permutation of session_num (1..N) per export.
    unique_sessions = list({r[1] for r in bucket_rows})
    rng = secrets.SystemRandom()
    rng.shuffle(unique_sessions)
    session_map = {key: idx for idx, key in enumerate(unique_sessions, start=1)}

    db_rows = [
        (b, session_map[sk], tt, ot, cl, pc, 0.0 if pc == 0 else float(cu))
        for (b, sk, tt, ot, cl, pc, cu) in bucket_rows
    ]
    db_rows.sort(key=lambda r: (r[0], r[1]))

    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(tmp_path)
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute(META_DDL)
        con.execute(BUCKETS_DDL)
        con.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            sorted(meta_items.items()),
        )
        if db_rows:
            con.executemany(
                "INSERT INTO buckets(bucket, session_num, total_tokens, output_tokens, calls, priced_calls, cost_usd) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                db_rows,
            )
        con.commit()
        con.close()
        con = None

        _fsync_file_path(tmp_path)
        size = os.lstat(tmp_path).st_size
        return tmp_name, size
    except BaseException:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        try:
            _unlink_in_dir(dir_fd, target_dir, tmp_name)
        except OSError:
            pass
        raise


def _normalize_export_rows(
    rows: Union[
        Sequence[Tuple[str, Any, int, int, int, int, float]],
        Callable[[], Sequence[Tuple[str, Any, int, int, int, int, float]]],
    ],
    *,
    max_bucket_str: Optional[str] = None,
) -> List[Tuple[str, Any, int, int, int, int, float]]:
    """Aggregate any duplicate (bucket, session_key) rows and drop invalid/future/zero-call rows."""
    merged: Dict[Tuple[str, Any], List[Any]] = {}
    for b, sk, tt, ot, cl, pc, cu in rows:
        if not _validate_bucket_15m(b, max_bucket_str):
            continue
        cl_i = int(cl)
        if cl_i <= 0:
            continue
        tt_i = max(0, int(tt))
        ot_i = max(0, min(tt_i, int(ot)))
        pc_i = max(0, min(cl_i, int(pc)))
        cu_f = float(cu) if pc_i > 0 and isinstance(cu, (int, float)) and math.isfinite(float(cu)) and float(cu) >= 0.0 else 0.0
        key = (b, sk)
        acc = merged.get(key)
        if acc is None:
            merged[key] = [tt_i, ot_i, cl_i, pc_i, cu_f]
        else:
            acc[0] += tt_i
            acc[1] += ot_i
            acc[2] += cl_i
            acc[3] += pc_i
            acc[4] += cu_f
    out: List[Tuple[str, Any, int, int, int, int, float]] = []
    for (b, sk), acc in merged.items():
        tt_i = min(acc[0], MAX_TOKENS_PER_ROW)
        ot_i = min(acc[1], tt_i)
        cl_i = min(acc[2], MAX_CALLS_PER_ROW)
        pc_i = min(acc[3], cl_i)
        cu_f = 0.0 if pc_i == 0 else min(acc[4], MAX_COST_PER_ROW)
        out.append((b, sk, tt_i, ot_i, cl_i, pc_i, cu_f))
    out.sort(key=lambda r: r[0])
    return out


def _select_archive_cutoff(
    active_rows: Sequence[Tuple[str, Any, int, int, int, int, float]],
    now_day: date,
    prev_archived_before: Optional[str],
) -> Optional[str]:
    """Select a UTC-day cutoff YYYY-MM-DD keeping active rows <= 400k (or <= 500k) without archiving today."""
    if not active_rows:
        return None
    # Count rows per UTC day in chronological order.
    day_counts: Dict[str, int] = {}
    for row in active_rows:
        day = row[0][:10]
        day_counts[day] = day_counts.get(day, 0) + 1
    sorted_days = sorted(day_counts.keys())
    if len(sorted_days) <= 1:
        return None

    default_cutoff = now_day - timedelta(days=ARCHIVE_KEEP_DAYS_DEFAULT)
    if prev_archived_before:
        prev_d = _parse_date_utc(prev_archived_before)
        if prev_d is not None and default_cutoff <= prev_d:
            default_cutoff = prev_d + timedelta(days=1)

    first_row_day = _parse_date_utc(sorted_days[0])
    if first_row_day is None:
        return None
    cutoff_day = max(default_cutoff, first_row_day + timedelta(days=1))
    # Never advance cutoff past today (archiving today would drop subsequent buckets today).
    if cutoff_day > now_day:
        return None
    min_keep_day = now_day - timedelta(days=ARCHIVE_KEEP_DAYS_MIN)

    # Precompute cumulative row counts for O(log D) day-stepping.
    total = len(active_rows)
    prefix_counts: List[int] = []
    running = 0
    for d in sorted_days:
        running += day_counts[d]
        prefix_counts.append(running)

    def _remaining_at(cut_str: str) -> int:
        idx = bisect.bisect_left(sorted_days, cut_str)
        dropped = prefix_counts[idx - 1] if idx > 0 else 0
        return total - dropped

    # Phase 1: advance from 180d toward 90d keeping <= ARCHIVE_TARGET_ROWS (400k).
    while _remaining_at(cutoff_day.isoformat()) > ARCHIVE_TARGET_ROWS and cutoff_day < min_keep_day and cutoff_day < now_day:
        cutoff_day += timedelta(days=1)

    # Phase 2: only if still > MAX_ACTIVE_ROWS (500k) even at 90d, advance day-by-day
    # strictly keeping cutoff_day <= now_day so today is never archived.
    if _remaining_at(cutoff_day.isoformat()) > MAX_ACTIVE_ROWS:
        while _remaining_at(cutoff_day.isoformat()) > MAX_ACTIVE_ROWS and cutoff_day < now_day:
            cutoff_day += timedelta(days=1)

    cut_str = cutoff_day.isoformat()
    if _remaining_at(cut_str) > MAX_ACTIVE_ROWS:
        return None
    if _remaining_at(cut_str) == total:
        # Must actually archive at least one row to make progress.
        return None
    return cut_str


def _atomic_verified_at_refresh(
    dir_fd: Optional[int],
    rollup_dir: Path,
    target_name: str,
    harness: str,
    source_id: str,
    new_verified_at: str,
    snapshot_seq: int,
    *,
    expected_orig_seq: int,
    expected_watermark: str,
    env: Optional[Mapping[str, str]],
    check_enabled: Optional[Callable[[], bool]],
) -> str:
    """Copy valid rollup to a temp file, bump verified_at & source_seq, fsync, and replace atomically."""
    tmp_name = f".{harness}.{source_id}.sqlite3.{secrets.token_hex(8)}.tmp"
    tmp_path = os.path.join(os.path.abspath(str(rollup_dir)), tmp_name)

    fd: Optional[int] = None
    con: Optional[sqlite3.Connection] = None
    try:
        fd = _open_in_dir(dir_fd, rollup_dir, tmp_name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        try:
            src_fd = _open_in_dir(dir_fd, rollup_dir, target_name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return "aborted"
        try:
            st = os.fstat(src_fd)
            _verify_private_file_stat(st, target_name)
            if st.st_size > MAX_FILE_BYTES:
                return "too_large"
            while True:
                chunk = os.read(src_fd, 65536)
                if not chunk:
                    break
                _write_all(fd, chunk)
        finally:
            os.close(src_fd)
        os.close(fd)
        fd = None

        con = sqlite3.connect(tmp_path)
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute("UPDATE meta SET value = ? WHERE key = 'verified_at'", (new_verified_at,))
        con.execute("UPDATE meta SET value = ? WHERE key = 'source_seq'", (str(snapshot_seq),))
        con.commit()
        con.close()
        con = None
        _fsync_file_path(tmp_path)

        with _publish_lock(dir_fd, rollup_dir, harness, source_id):
            if is_unified_disabled_by_env(env):
                return "disabled"
            if check_enabled is not None and not check_enabled():
                return "disabled"
            cur_meta = _read_own_valid_meta(dir_fd, rollup_dir, target_name, harness, source_id)
            if cur_meta is None:
                return "aborted"
            if (
                cur_meta["source_seq"] != expected_orig_seq
                or cur_meta["source_watermark"] != expected_watermark
                or cur_meta["source_seq"] >= snapshot_seq
            ):
                return "superseded"
            _replace_in_dir(dir_fd, rollup_dir, tmp_name, target_name)
            _fsync_dir_fd(dir_fd)
            tmp_name = ""
            return "verified"
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name:
            try:
                _unlink_in_dir(dir_fd, rollup_dir, tmp_name)
            except OSError:
                pass


def _cleanup_source_archives_locked(
    rollup_dir: Path,
    harness: str,
    source_id: str,
    *,
    clean_tmps: bool = True,
    exclude_tmp: str = "",
) -> int:
    """Remove all archive slices (and optionally temp files) for (harness, source_id). Caller holds _publish_lock."""
    arch_dir = rollup_dir / "archive"
    if not os.path.lexists(str(arch_dir)):
        return 0
    removed = 0
    arch_fd: Optional[int] = None
    try:
        arch_fd, _ = _open_verified_dir(arch_dir, check_managed_parent=False)
        for name in list(os.listdir(arch_fd if arch_fd is not None else str(arch_dir))):
            m = ARCHIVE_FILENAME_RE.fullmatch(name)
            if not m or m.group(1) != harness or m.group(2) != source_id:
                continue
            ast = (
                os.lstat(name, dir_fd=arch_fd)
                if arch_fd is not None
                else os.lstat(os.path.join(os.path.abspath(str(arch_dir)), name))
            )
            if _is_reparse_or_symlink(ast) or not stat.S_ISREG(ast.st_mode):
                continue
            if _unlink_in_dir(arch_fd, arch_dir, name):
                removed += 1
        if clean_tmps:
            prefix = f".{harness}.{source_id}.archive."
            for name in list(os.listdir(arch_fd if arch_fd is not None else str(arch_dir))):
                if name == exclude_tmp or not name.startswith(prefix) or ".tmp" not in name:
                    continue
                try:
                    ast = (
                        os.lstat(name, dir_fd=arch_fd)
                        if arch_fd is not None
                        else os.lstat(os.path.join(os.path.abspath(str(arch_dir)), name))
                    )
                    if _is_reparse_or_symlink(ast) or not stat.S_ISREG(ast.st_mode):
                        continue
                    _unlink_in_dir(arch_fd, arch_dir, name)
                except OSError:
                    continue
        _fsync_dir_fd(arch_fd)
    finally:
        if arch_fd is not None:
            os.close(arch_fd)
    return removed


def _source_may_have_archives(rollup_dir: Path, harness: str, source_id: str) -> bool:
    """Return whether (harness, source_id) has archive slices, or True if that can't be determined."""
    arch_dir = os.path.join(os.path.abspath(str(rollup_dir)), "archive")
    try:
        names = os.listdir(arch_dir)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for name in names:
        m = ARCHIVE_FILENAME_RE.fullmatch(name)
        if m and m.group(1) == harness and m.group(2) == source_id:
            return True
    return False


def _unreadable_rollup_warning(rollup_dir: Path, harness: str, source_id: str) -> Optional[str]:
    """Explain why publishing is blocked, or return None if it isn't.

    Call only after _read_own_valid_meta() rejected the active file. Only that
    file records the totals of the archived history, so replacing it would lose
    them for good; a wrong file mode (say, after a restore from backup) is
    enough for it to be rejected. With no archives there is nothing to lose,
    because the active rows are rebuilt from the local index.
    """
    target = os.path.join(os.path.abspath(str(rollup_dir)), f"{harness}.{source_id}.sqlite3")
    if not os.path.lexists(target) or not _source_may_have_archives(rollup_dir, harness, source_id):
        return None
    return (
        "Publishing is paused because this profile's rollup file can't be read, and replacing it "
        f"would lose its archived history. Check that you own the file and run: chmod 600 {shlex.quote(target)} "
        "- If the file is damaged, give up the archived history with: "
        f"token_usage_admin.py delete-rollup --harness {harness} {source_id}"
    )


def own_rollup_blocked_warning(
    harness: str,
    source_id: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the warning to show when write_rollup() refuses to replace our own rollup file."""
    validate_harness(harness)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    if rollup_dir is None or not source_id:
        return None
    warning = _unreadable_rollup_warning(rollup_dir, harness, source_id)
    if warning is None:
        return None
    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        name = f"{harness}.{source_id}.sqlite3"
        return warning if _read_own_valid_meta(dir_fd, rollup_dir, name, harness, source_id) is None else None
    except OSError:
        return None  # The directory itself is unusable, which read_rollups() reports.
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


def write_rollup(
    *,
    harness: str,
    canonical_root: str,
    plugin_version: str,
    pricing_catalog_version: str,
    pricing_fingerprint: str,
    source_watermark: str,
    rows: Union[
        Sequence[Tuple[str, Any, int, int, int, int, float]],
        Callable[[], Sequence[Tuple[str, Any, int, int, int, int, float]]],
    ],
    profile_label: str = "",
    host_label: str = "",
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
    snapshot_seq: Optional[int] = None,
    check_enabled: Optional[Callable[[], bool]] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Atomically publish this profile's Format 1 SQLite rollup with sticky 500k archival.

    If state_dir is given, record the source_id there first, so that a later
    export or opt-out can find the file even if .host_id is lost.
    """
    validate_harness(harness)
    now_dt = _as_utc(now)
    now_iso = format_utc_iso(now_dt)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    base_res: Dict[str, Any] = {
        "status": "error",
        "error": None,
        "warning": None,
        "rollup_dir": str(rollup_dir) if rollup_dir is not None else None,
        "own_source_id": "",
        "xdg_data_home_active": info["xdg_data_home_active"],
        "rollup_dir_env_active": info["rollup_dir_env_active"],
        "rows_written": 0,
        "archived_file": None,
    }

    if is_unified_disabled_by_env(env):
        base_res["status"] = "disabled"
        return base_res
    if check_enabled is not None and not check_enabled():
        base_res["status"] = "disabled"
        return base_res
    if rollup_dir is None:
        base_res["error"] = info["error"] or "rollup_dir_unavailable"
        return base_res

    clean_label = validate_profile_label(profile_label)
    clean_host = validate_profile_label(host_label)
    if not PLUGIN_VERSION_RE.fullmatch(plugin_version):
        plugin_version = "0.0.0"
    if not CATALOG_STR_RE.fullmatch(pricing_catalog_version):
        pricing_catalog_version = "custom"
    if not CATALOG_STR_RE.fullmatch(pricing_fingerprint):
        pricing_fingerprint = hashlib.sha256(pricing_fingerprint.encode("utf-8")).hexdigest()
    if not WATERMARK_RE.fullmatch(source_watermark):
        source_watermark = hashlib.sha256(source_watermark.encode("utf-8")).hexdigest()

    is_default = bool(info["is_default"])
    dir_fd: Optional[int] = None
    tmp_name = ""
    arch_tmp_name = ""
    arch_final_name: Optional[str] = None
    try:
        dir_fd, _ = _ensure_rollup_dir(rollup_dir, is_default_path=is_default)
        try:
            salt = _get_or_create_host_id(dir_fd, rollup_dir, create=True)
        except TimeoutError:
            raise
        except (OSError, ValueError):
            salt = None
        if not salt:
            base_res["error"] = "host_id_unavailable"
            base_res["warning"] = host_id_warning(env=env)
            return base_res
        source_id = hashlib.sha256(f"{salt}\0{canonical_root}".encode("utf-8")).hexdigest()[:16]
        base_res["own_source_id"] = source_id
        if state_dir is not None:
            try:
                _update_published(state_dir, harness, canonical_root, rollup_dir, add=source_id)
            except OSError:
                base_res["error"] = "state_dir_not_writable"
                return base_res
        target_name = f"{harness}.{source_id}.sqlite3"

        existing_meta = _read_own_valid_meta(dir_fd, rollup_dir, target_name, harness, source_id)
        existing_seq = existing_meta["source_seq"] if existing_meta is not None else 0
        if existing_meta is not None and snapshot_seq is not None and existing_seq >= snapshot_seq:
            base_res["status"] = "superseded"
            return base_res
        seq = snapshot_seq if snapshot_seq is not None else max(time.time_ns(), existing_seq + 1)

        # Unchanged watermark fast path (with 15-minute atomic verified_at refresh).
        if (
            existing_meta is not None
            and existing_meta["source_watermark"] == source_watermark
            and existing_meta.get("profile_label", "") == clean_label
            and existing_meta.get("host_label", "") == clean_host
        ):
            prev_ver_dt = _parse_iso_utc(existing_meta["verified_at"])
            if prev_ver_dt is not None and (now_dt - prev_ver_dt).total_seconds() < VERIFIED_REFRESH_INTERVAL_SECONDS:
                base_res["status"] = "unchanged"
                return base_res
            ref_status = _atomic_verified_at_refresh(
                dir_fd,
                rollup_dir,
                target_name,
                harness,
                source_id,
                now_iso,
                seq,
                expected_orig_seq=existing_seq,
                expected_watermark=source_watermark,
                env=env,
                check_enabled=check_enabled,
            )
            base_res["status"] = ref_status
            if ref_status == "too_large":
                base_res["error"] = "rollup_file_exceeds_32mib"
                return base_res
            if ref_status == "aborted":
                # File vanished during refresh; fall through to full write.
                existing_meta = None
            else:
                return base_res

        # Full export path.
        max_bucket_str = floor_bucket_15m(now_dt + timedelta(hours=24))
        raw_rows = rows() if callable(rows) else rows
        all_rows = _normalize_export_rows(raw_rows, max_bucket_str=max_bucket_str)

        prev_archive = existing_meta["archive"] if existing_meta is not None else None
        prev_archived_before: Optional[str] = prev_archive["archived_before"] if prev_archive else None

        if prev_archived_before is not None:
            active_rows = [r for r in all_rows if r[0] >= prev_archived_before]
            archived_state: Optional[Dict[str, Any]] = dict(prev_archive)  # type: ignore[arg-type]
        else:
            active_rows = all_rows
            archived_state = None

        # Compute overall activity span before pruning rows into archive.
        span_candidates_first: List[str] = []
        span_candidates_last: List[str] = []
        if existing_meta is not None and prev_archive is not None and existing_meta["first_activity"]:
            span_candidates_first.append(existing_meta["first_activity"])
            span_candidates_last.append(existing_meta["last_activity"])
        if active_rows:
            span_candidates_first.append(bucket_15m_to_iso(active_rows[0][0]))
            span_candidates_last.append(bucket_15m_to_iso(active_rows[-1][0]))
        elif all_rows and prev_archive is not None:
            span_candidates_first.append(bucket_15m_to_iso(all_rows[0][0]))
            span_candidates_last.append(bucket_15m_to_iso(all_rows[-1][0]))

        # Sticky 500k cold archive rollover (staged as .tmp outside lock; published inside _publish_lock).
        archive_written_path: Optional[str] = None
        if len(active_rows) > MAX_ACTIVE_ROWS:
            if check_enabled is not None and not check_enabled():
                base_res["status"] = "disabled"
                return base_res
            cutoff = _select_archive_cutoff(active_rows, now_dt.date(), prev_archived_before)
            if cutoff is None:
                base_res["status"] = "too_large"
                base_res["error"] = "active_rows_exceed_limit"
                return base_res
            archive_slice = [r for r in active_rows if r[0] < cutoff]
            remaining_active = [r for r in active_rows if r[0] >= cutoff]
            if len(remaining_active) > MAX_ACTIVE_ROWS:
                base_res["status"] = "too_large"
                base_res["error"] = "active_rows_exceed_limit"
                return base_res

            if archive_slice:
                arch_dir = rollup_dir / "archive"
                _mkdir_private(os.path.abspath(str(arch_dir)))
                arch_fd, _ = _open_verified_dir(arch_dir, check_managed_parent=False)
                try:
                    first_day = archive_slice[0][0][:10].replace("-", "")
                    last_day = archive_slice[-1][0][:10].replace("-", "")
                    arch_final_name = f"{harness}.{source_id}.{first_day}_{last_day}.sqlite3"
                    arch_meta: Dict[str, str] = {
                        "format_version": FORMAT_VERSION,
                        "harness": harness,
                        "source_id": source_id,
                        "plugin_version": plugin_version,
                        "generated_at": now_iso,
                        "verified_at": now_iso,
                        "source_watermark": source_watermark,
                        "source_seq": str(seq),
                        "first_activity": bucket_15m_to_iso(archive_slice[0][0]),
                        "last_activity": bucket_15m_to_iso(archive_slice[-1][0]),
                        "pricing_catalog_version": pricing_catalog_version,
                        "pricing_fingerprint": pricing_fingerprint,
                    }
                    if clean_label:
                        arch_meta["profile_label"] = clean_label
                    if clean_host:
                        arch_meta["host_label"] = clean_host

                    arch_tmp_name, _ = _write_format1_db(
                        arch_fd,
                        arch_dir,
                        f".{harness}.{source_id}.archive",
                        arch_meta,
                        archive_slice,
                    )
                finally:
                    if arch_fd is not None:
                        os.close(arch_fd)

                remaining_keys = {r[1] for r in remaining_active}
                arch_only_sessions = len({r[1] for r in archive_slice} - remaining_keys)
                slice_tt = sum(r[2] for r in archive_slice)
                slice_ot = sum(r[3] for r in archive_slice)
                slice_cl = sum(r[4] for r in archive_slice)
                slice_pc = sum(r[5] for r in archive_slice)
                slice_cu = sum(r[6] for r in archive_slice)

                if archived_state is None:
                    archived_state = {
                        "archived_before": cutoff,
                        "archived_total_tokens": slice_tt,
                        "archived_output_tokens": slice_ot,
                        "archived_calls": slice_cl,
                        "archived_priced_calls": slice_pc,
                        "archived_sessions": arch_only_sessions,
                        "archived_cost_usd": slice_cu,
                    }
                else:
                    archived_state = {
                        "archived_before": cutoff,
                        "archived_total_tokens": archived_state["archived_total_tokens"] + slice_tt,
                        "archived_output_tokens": archived_state["archived_output_tokens"] + slice_ot,
                        "archived_calls": archived_state["archived_calls"] + slice_cl,
                        "archived_priced_calls": archived_state["archived_priced_calls"] + slice_pc,
                        "archived_sessions": archived_state["archived_sessions"] + arch_only_sessions,
                        "archived_cost_usd": archived_state["archived_cost_usd"] + slice_cu,
                    }
                active_rows = remaining_active

        if len(active_rows) > ARCHIVE_WARN_ROWS:
            base_res["warning"] = (
                f"Active rollup has {len(active_rows):,} rows (approaching {MAX_ACTIVE_ROWS:,} archival threshold)."
            )

        has_archived_tokens = bool(archived_state and archived_state["archived_total_tokens"] > 0)
        if not active_rows and not has_archived_tokens:
            first_act = ""
            last_act = ""
        else:
            if not span_candidates_first and archived_state is not None:
                # Fallback quarter if prior meta lacked span while archived history exists.
                fallback_iso = f"{archived_state['archived_before']}T00:00:00Z"
                span_candidates_first.append(fallback_iso)
                span_candidates_last.append(fallback_iso)
            first_act = min(span_candidates_first)
            last_act = max(span_candidates_last)

        meta_items: Dict[str, str] = {
            "format_version": FORMAT_VERSION,
            "harness": harness,
            "source_id": source_id,
            "plugin_version": plugin_version,
            "generated_at": now_iso,
            "verified_at": now_iso,
            "source_watermark": source_watermark,
            "source_seq": str(seq),
            "first_activity": first_act,
            "last_activity": last_act,
            "pricing_catalog_version": pricing_catalog_version,
            "pricing_fingerprint": pricing_fingerprint,
        }
        if clean_label:
            meta_items["profile_label"] = clean_label
        if clean_host:
            meta_items["host_label"] = clean_host
        if archived_state is not None:
            meta_items["archived_before"] = str(archived_state["archived_before"])
            meta_items["archived_total_tokens"] = str(int(archived_state["archived_total_tokens"]))
            meta_items["archived_output_tokens"] = str(int(archived_state["archived_output_tokens"]))
            meta_items["archived_calls"] = str(int(archived_state["archived_calls"]))
            meta_items["archived_priced_calls"] = str(int(archived_state["archived_priced_calls"]))
            meta_items["archived_sessions"] = str(int(archived_state["archived_sessions"]))
            acost = 0.0 if int(archived_state["archived_priced_calls"]) == 0 else float(archived_state["archived_cost_usd"])
            meta_items["archived_cost_usd"] = repr(acost)

        # Build temp DB outside the publication lock.
        tmp_name, size = _write_format1_db(
            dir_fd,
            rollup_dir,
            f".{harness}.{source_id}.sqlite3",
            meta_items,
            active_rows,
        )
        if size > MAX_FILE_BYTES:
            base_res["status"] = "too_large"
            base_res["error"] = "rollup_file_exceeds_32mib"
            return base_res

        # Acquire publication lock and enforce single publication/revocation ordering rule.
        with _publish_lock(dir_fd, rollup_dir, harness, source_id):
            if is_unified_disabled_by_env(env):
                base_res["status"] = "disabled"
                return base_res
            if check_enabled is not None and not check_enabled():
                base_res["status"] = "disabled"
                return base_res
            cur_meta = _read_own_valid_meta(dir_fd, rollup_dir, target_name, harness, source_id)
            if cur_meta is not None and cur_meta["source_seq"] >= seq:
                base_res["status"] = "superseded"
                return base_res
            cur_archive = cur_meta["archive"] if cur_meta is not None else None
            if cur_archive != prev_archive:
                base_res["status"] = "superseded"
                return base_res
            if cur_meta is None:
                blocked = _unreadable_rollup_warning(rollup_dir, harness, source_id)
                if blocked is not None:
                    base_res["status"] = "blocked_unreadable_rollup"
                    base_res["error"] = "active_rollup_unreadable"
                    base_res["warning"] = blocked
                    return base_res
            # Archive slices are orphans only when their active file is gone.
            if not os.path.lexists(os.path.join(os.path.abspath(str(rollup_dir)), target_name)):
                try:
                    _cleanup_source_archives_locked(
                        rollup_dir, harness, source_id, clean_tmps=False, exclude_tmp=arch_tmp_name
                    )
                except OSError:
                    pass
            # Commit staged archive slice strictly inside _publish_lock after all checks pass.
            if arch_tmp_name and arch_final_name:
                arch_dir = rollup_dir / "archive"
                arch_fd, _ = _open_verified_dir(arch_dir, check_managed_parent=False)
                try:
                    _replace_in_dir(arch_fd, arch_dir, arch_tmp_name, arch_final_name)
                    _fsync_dir_fd(arch_fd)
                    arch_tmp_name = ""
                    archive_written_path = str(arch_dir / arch_final_name)
                finally:
                    if arch_fd is not None:
                        os.close(arch_fd)
            _replace_in_dir(dir_fd, rollup_dir, tmp_name, target_name)
            _fsync_dir_fd(dir_fd)
            tmp_name = ""
            _cleanup_stale_tmps(
                dir_fd,
                rollup_dir,
                f".{harness}.{source_id}.sqlite3.",
                min_age_seconds=STALE_TMP_AGE_SECONDS,
            )

        base_res["status"] = "exported"
        base_res["rows_written"] = len(active_rows)
        base_res["archived_file"] = archive_written_path
        return base_res
    except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
        base_res["status"] = "error"
        base_res["error"] = type(exc).__name__
        return base_res
    finally:
        if tmp_name and rollup_dir is not None:
            try:
                _unlink_in_dir(dir_fd, rollup_dir, tmp_name)
            except OSError:
                pass
        if arch_tmp_name and rollup_dir is not None:
            try:
                arch_dir = rollup_dir / "archive"
                arch_fd, _ = _open_verified_dir(arch_dir, check_managed_parent=False)
                try:
                    _unlink_in_dir(arch_fd, arch_dir, arch_tmp_name)
                finally:
                    if arch_fd is not None:
                        os.close(arch_fd)
            except OSError:
                pass
        if dir_fd is not None:
            os.close(dir_fd)


def _delete_rollup_locked(
    dir_fd: Optional[int],
    rollup_dir: Path,
    harness: str,
    source_id: str,
    result: Dict[str, Any],
) -> None:
    """Unlink active file, temp files, and archive slices while holding _publish_lock."""
    target_name = f"{harness}.{source_id}.sqlite3"
    try:
        try:
            st = (
                os.lstat(target_name, dir_fd=dir_fd)
                if dir_fd is not None
                else os.lstat(os.path.join(os.path.abspath(str(rollup_dir)), target_name))
            )
            if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                result["error"] = "unsafe_rollup_file"
                return
            result["removed_active"] = _unlink_in_dir(dir_fd, rollup_dir, target_name)
        except FileNotFoundError:
            pass

        result["removed_tmp"] = _cleanup_stale_tmps(
            dir_fd,
            rollup_dir,
            f".{harness}.{source_id}.sqlite3.",
            min_age_seconds=0.0,
        )

        # Remove matching archive slices in rollup_dir/archive/.
        result["removed_archives"] = _cleanup_source_archives_locked(rollup_dir, harness, source_id)
        _fsync_dir_fd(dir_fd)
    finally:
        result["deleted"] = bool(result["removed_active"] or result["removed_archives"] > 0)


def delete_rollup(
    harness: str,
    source_id: str,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Safely delete active rollup, archive slices, and stale temp files for (harness, source_id)."""
    validate_harness(harness)
    validate_source_id(source_id)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    result: Dict[str, Any] = {
        "deleted": False,
        "removed_active": False,
        "removed_archives": 0,
        "removed_tmp": 0,
        "rollup_dir": str(rollup_dir) if rollup_dir is not None else None,
        "error": None,
    }
    if rollup_dir is None:
        result["error"] = info["error"] or "rollup_dir_unavailable"
        return result
    if not os.path.lexists(str(rollup_dir)):
        return result

    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        with _publish_lock(dir_fd, rollup_dir, harness, source_id):
            _delete_rollup_locked(dir_fd, rollup_dir, harness, source_id, result)
        return result
    except (OSError, ValueError, TimeoutError) as exc:
        result["error"] = type(exc).__name__
        return result
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


# ---------------------------------------------------------------------------
# Record of this profile's published source_ids
# ---------------------------------------------------------------------------
#
# A source_id depends on rollup_dir/.host_id. If that file is lost, the next
# export gets a new ID, and nothing in the old file says which profile wrote it.
# So each profile lists the IDs it has published in its state directory. This is
# not in preferences.json, which users copy between machines: there, the IDs
# would belong to another machine's rollups.

PUBLISHED_RECORD_NAME = ".published_rollup.json"
PUBLISHED_LOCK_NAME = ".published_rollup.lock"
_PUBLISHED_KEYS = ("harness", "canonical_root", "rollup_dir", "source_id")


def _read_published(state_dir: Path) -> List[Dict[str, str]]:
    """Return the record's entries. Raise OSError if it exists but can't be read."""
    try:
        fd = _open_in_dir(None, state_dir, PUBLISHED_RECORD_NAME, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except (FileNotFoundError, NotADirectoryError):
        return []
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            raise PermissionError(f"Unsafe {PUBLISHED_RECORD_NAME}")
        raw = fh.read(MAX_PUBLISHED_RECORD_BYTES)
    try:
        items = json.loads(raw.decode("utf-8"))["published"]
    except (ValueError, KeyError, TypeError):
        return []  # Damaged: nothing in it can be recovered.
    if not isinstance(items, list):
        return []
    return [
        {k: item[k] for k in _PUBLISHED_KEYS}
        for item in items
        if isinstance(item, dict)
        and all(isinstance(item.get(k), str) for k in _PUBLISHED_KEYS)
        and SOURCE_ID_RE.fullmatch(item["source_id"])
    ]


def _published_key(harness: str, canonical_root: str, rollup_dir: Path) -> Tuple[str, str, str]:
    return harness, canonical_root, os.path.normcase(os.path.realpath(str(rollup_dir)))


def published_source_ids(state_dir: Path, harness: str, canonical_root: str, rollup_dir: Path) -> List[str]:
    """Return the recorded IDs that belong to exactly this profile and rollup directory.

    Never act on other entries: profiles that share a --plugin-data directory
    also share the record. Raise OSError if the record can't be read.
    """
    key = _published_key(harness, canonical_root, rollup_dir)
    return [
        item["source_id"]
        for item in _read_published(state_dir)
        if (item["harness"], item["canonical_root"], item["rollup_dir"]) == key
    ]


def _update_published(
    state_dir: Path,
    harness: str,
    canonical_root: str,
    rollup_dir: Path,
    *,
    add: Optional[str] = None,
    drop: Optional[str] = None,
) -> None:
    """Add or drop one source_id in the record, leaving every other entry alone."""
    known = published_source_ids(state_dir, harness, canonical_root, rollup_dir)
    if (add is None or add in known) and (drop is None or drop not in known):
        return
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = _published_key(harness, canonical_root, rollup_dir)
    with _exclusive_lock(None, state_dir, PUBLISHED_LOCK_NAME):
        items = _read_published(state_dir)
        for source_id in (add, drop):
            if source_id is not None:
                entry = dict(zip(_PUBLISHED_KEYS, (*key, source_id)))
                items = [item for item in items if item != entry]
                if source_id == add:
                    items.append(entry)
        tmp_name = f"{PUBLISHED_RECORD_NAME}.{secrets.token_hex(8)}.tmp"
        fd = _open_in_dir(None, state_dir, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            try:
                _write_all(fd, (json.dumps({"published": items}, indent=2) + "\n").encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            _replace_in_dir(None, state_dir, tmp_name, PUBLISHED_RECORD_NAME)
        except BaseException:
            try:
                _unlink_in_dir(None, state_dir, tmp_name)
            except OSError:
                pass
            raise


def host_id_warning(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return how to repair a .host_id file that exists but can't be used, or None."""
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    if rollup_dir is None:
        return None
    path = os.path.join(os.path.abspath(str(rollup_dir)), ".host_id")
    prefix = f"Publishing is paused because {path} "
    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
    except OSError:
        return None  # The directory itself is unusable, which read_rollups() reports.
    try:
        _read_host_id(dir_fd, rollup_dir)
    except OSError:
        return prefix + f"can't be read. Check that you own the file and run: chmod 600 {shlex.quote(path)}"
    except ValueError:
        return prefix + f"is damaged. To give this machine a new ID, run: rm {shlex.quote(path)}"
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    return None


def _rollup_files_present(rollup_dir: Path, harness: str, source_id: Optional[str] = None) -> bool:
    """Return whether rollups or archives of harness (or of one source) exist, or True if unknown."""
    root = os.path.abspath(str(rollup_dir))
    for path, pattern in ((root, ACTIVE_FILENAME_RE), (os.path.join(root, "archive"), ARCHIVE_FILENAME_RE)):
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        for name in names:
            m = pattern.fullmatch(name)
            if m and m.group(1) == harness and source_id in (None, m.group(2)):
                return True
    return False


def delete_own_rollups(
    harness: str,
    canonical_root: Optional[str],
    state_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Delete every rollup this profile is known to have published.

    Set action to "delete_error" and explain in error unless they are all
    confirmed gone, since other profiles would keep counting what is left.
    """
    validate_harness(harness)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    result: Dict[str, Any] = {
        "action": "delete_error",
        "deleted": False,
        "removed_active": False,
        "removed_archives": 0,
        "removed_tmp": 0,
        "rollup_dir": str(rollup_dir) if rollup_dir is not None else None,
        "source_ids": [],
        "error": None,
    }
    if rollup_dir is None or info["error"]:
        result["error"] = info["error"] or "rollup_dir_unavailable"
        return result
    if not canonical_root:
        result["error"] = "missing_canonical_root"
        return result
    if not os.path.lexists(str(rollup_dir)):
        result["action"] = "deleted"
        return result
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        if dir_fd is not None:
            os.close(dir_fd)
    except OSError as exc:
        result["error"] = f"rollup_dir_unreadable: {exc}"
        return result

    live_id = compute_source_id(rollup_dir, canonical_root, env=env, create=False)
    source_ids = [live_id] if live_id else []
    try:
        recorded = published_source_ids(state_dir, harness, canonical_root, rollup_dir)
        source_ids += [sid for sid in recorded if sid != live_id]
    except OSError as exc:
        result["error"] = f"could not confirm that every rollup was removed: {PUBLISHED_RECORD_NAME}: {exc}"
    if not source_ids and result["error"] is None and _rollup_files_present(rollup_dir, harness):
        result["error"] = (
            f"could not confirm that this profile's rollup was removed: {rollup_dir} has {harness} rollups, "
            "but .host_id, which identifies this profile's, is missing or can't be read. "
            "Run token_usage_admin.py list-rollups, then delete-rollup SOURCE_ID for any that is this profile's."
        )
    for source_id in source_ids:
        res = delete_rollup(harness, source_id, env=env)
        result["source_ids"].append(source_id)
        result["deleted"] = result["deleted"] or res["deleted"]
        result["removed_active"] = result["removed_active"] or res["removed_active"]
        result["removed_archives"] += res["removed_archives"]
        result["removed_tmp"] += res["removed_tmp"]
        error = res["error"]
        if error is None and _rollup_files_present(rollup_dir, harness, source_id):
            error = f"could not confirm that {harness}.{source_id} was removed"
        if error is None:
            forget_published(harness, source_id, canonical_root, state_dir, env=env)
        elif result["error"] is None:
            result["error"] = error
    if result["error"] is None:
        result["action"] = "deleted"
    return result


def opt_out_message(sync: Any) -> str:
    """Say what opting out did to this profile's rollup files, from its unified_rollup_sync.

    Claim removal only when files were removed: users rely on this to know
    that their exported history is gone.
    """
    sync = sync if isinstance(sync, Mapping) else {}
    if sync.get("error"):
        return f"Unified rollup disabled, but rollup file cleanup failed: {sync['error']}"
    if sync.get("action") == "delete_skipped_env_isolation":
        return (
            "Unified rollup disabled. Rollup files were not removed, because this session's environment "
            "overrides isolate it from the shared rollup directory."
        )
    if sync.get("deleted") is True:
        return "Unified rollup disabled and this profile's rollup files removed."
    return "Unified rollup disabled. This profile had no rollup files to remove."


def forget_published(
    harness: str,
    source_id: str,
    canonical_root: Optional[str],
    state_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Drop source_id from the record once its files are gone."""
    rollup_dir: Optional[Path] = resolve_rollup_dir_info(env=env)["path"]
    if rollup_dir is None or not canonical_root or _rollup_files_present(rollup_dir, harness, source_id):
        return
    try:
        _update_published(state_dir, harness, canonical_root, rollup_dir, drop=source_id)
    except OSError:
        pass  # A leftover entry is harmless: deleting it again does nothing.


def _old_rollup_has_archive(dir_fd: Optional[int], rollup_dir: Path, harness: str, source_id: str) -> bool:
    """Return whether deleting an old rollup could lose archived history."""
    if _source_may_have_archives(rollup_dir, harness, source_id):
        return True
    name = f"{harness}.{source_id}.sqlite3"
    if not os.path.lexists(os.path.join(os.path.abspath(str(rollup_dir)), name)):
        return False
    meta = _read_own_valid_meta(dir_fd, rollup_dir, name, harness, source_id)
    return meta is None or meta["archive"] is not None


def _handle_old_rollups(
    harness: str,
    canonical_root: str,
    state_dir: Path,
    current_id: str,
    env: Optional[Mapping[str, str]],
    *,
    retire: bool,
) -> Optional[str]:
    """Return a warning about old rollups to delete by hand; with retire, delete the rest."""
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    if rollup_dir is None or not current_id:
        return None
    kept: List[str] = []
    dir_fd: Optional[int] = None
    try:
        old_ids = [
            sid
            for sid in published_source_ids(state_dir, harness, canonical_root, rollup_dir)
            if sid != current_id
        ]
        if not old_ids:
            return None
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        for old_id in old_ids:
            if not retire:
                if _old_rollup_has_archive(dir_fd, rollup_dir, harness, old_id):
                    kept.append(old_id)
                continue
            with _publish_lock(dir_fd, rollup_dir, harness, old_id):
                if _old_rollup_has_archive(dir_fd, rollup_dir, harness, old_id):
                    kept.append(old_id)
                    continue
                _delete_rollup_locked(dir_fd, rollup_dir, harness, old_id, {"removed_active": False, "removed_archives": 0})
            forget_published(harness, old_id, canonical_root, state_dir, env=env)
    except OSError:
        pass  # The next export tries again.
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    if not kept:
        return None
    return (
        "This profile got a new rollup ID because .host_id was lost, and an earlier rollup with archived "
        "history was kept. Other profiles may count its usage twice until you remove it with: "
        + "; ".join(f"token_usage_admin.py delete-rollup --harness {harness} {sid}" for sid in kept)
    )


def retire_old_rollups(
    export_result: Dict[str, Any],
    harness: str,
    canonical_root: str,
    state_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """After a successful export, delete what this profile published under earlier IDs."""
    if export_result.get("status") in ("exported", "unchanged", "verified"):
        warning = _handle_old_rollups(
            harness, canonical_root, state_dir, str(export_result.get("own_source_id") or ""), env, retire=True
        )
        export_result["warning"] = export_result.get("warning") or warning
    return export_result


def own_source_pairs(
    harness: str,
    canonical_root: Optional[str],
    state_dir: Path,
    own_source_id: str,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Tuple[str, str], ...]:
    """Return the (harness, source_id) pairs a unified report must not add to its live totals."""
    source_ids = [own_source_id] if own_source_id else []
    rollup_dir: Optional[Path] = resolve_rollup_dir_info(env=env)["path"]
    if canonical_root and rollup_dir is not None:
        try:
            source_ids += published_source_ids(state_dir, harness, canonical_root, rollup_dir)
        except OSError:
            pass
    return tuple((harness, sid) for sid in dict.fromkeys(source_ids))


def own_rollup_warning(
    harness: str,
    canonical_root: Optional[str],
    state_dir: Path,
    own_source_id: str,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return what needs the user's attention about this profile's own rollup files, if anything."""
    warning = host_id_warning(env=env) or own_rollup_blocked_warning(harness, own_source_id, env=env)
    if warning is None and canonical_root:
        warning = _handle_old_rollups(harness, canonical_root, state_dir, own_source_id, env, retire=False)
    return warning


def delete_stale_peer_rollup(
    harness: str,
    source_id: str,
    env: Optional[Mapping[str, str]] = None,
    *,
    min_age_seconds: int = EVICTABLE_STALE_SECONDS,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Atomically verify staleness (meta-only) and delete a peer rollup under _publish_lock.

    Returns a uniform non-oracle error whenever the target is absent, unreadable,
    or fresher than min_age_seconds so callers cannot probe peer existence.
    """
    validate_harness(harness)
    validate_source_id(source_id)
    now_dt = _as_utc(now)
    info = resolve_rollup_dir_info(env=env)
    rollup_dir: Optional[Path] = info["path"]
    not_eligible_msg = "Source is not eligible for stale eviction (missing, unreadable, or not stale)."
    result: Dict[str, Any] = {
        "deleted": False,
        "removed_active": False,
        "removed_archives": 0,
        "removed_tmp": 0,
        "rollup_dir": str(rollup_dir) if rollup_dir is not None else None,
        "status": "not_eligible",
        "error": None,
    }
    if rollup_dir is None:
        result["error"] = info["error"] or "rollup_dir_unavailable"
        return result
    if not os.path.lexists(str(rollup_dir)):
        result["error"] = not_eligible_msg
        return result

    dir_fd: Optional[int] = None
    try:
        dir_fd, _ = _open_verified_dir(rollup_dir, check_managed_parent=bool(info["is_default"]))
        target_name = f"{harness}.{source_id}.sqlite3"
        with _publish_lock(dir_fd, rollup_dir, harness, source_id):
            meta = _read_own_valid_meta(dir_fd, rollup_dir, target_name, harness, source_id)
            if meta is None:
                result["error"] = not_eligible_msg
                return result
            ver_dt = _parse_iso_utc(meta["verified_at"])
            if ver_dt is None or (now_dt - ver_dt).total_seconds() <= min_age_seconds:
                result["error"] = not_eligible_msg
                return result
            _delete_rollup_locked(dir_fd, rollup_dir, harness, source_id, result)
            if result["error"] is None and result["deleted"]:
                result["status"] = "deleted"
        return result
    except (OSError, ValueError, TimeoutError) as exc:
        result["error"] = type(exc).__name__
        return result
    finally:
        if dir_fd is not None:
            os.close(dir_fd)


# ---------------------------------------------------------------------------
# Live own-profile source builder & Unified aggregation (combine)
# ---------------------------------------------------------------------------


def build_live_source(
    *,
    harness: str,
    source_id: str,
    plugin_version: str,
    rows: Union[
        Sequence[Tuple[str, Any, int, int, int, int, float]],
        Callable[[], Sequence[Tuple[str, Any, int, int, int, int, float]]],
    ],
    profile_label: str = "",
    host_label: str = "",
    since_bucket: Optional[str] = None,
    until_bucket: Optional[str] = None,
    granularity: str = "1d",
    now: Optional[datetime] = None,
    archive: Optional[Mapping[str, Any]] = None,
    first_activity_override: Optional[str] = None,
    last_activity_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Build an in-memory source record for the active profile using identical filtering to read_rollups."""
    validate_harness(harness)
    now_dt = _as_utc(now)
    now_iso = format_utc_iso(now_dt)
    max_bucket_str = floor_bucket_15m(now_dt + timedelta(hours=24))
    norm_rows = _normalize_export_rows(rows, max_bucket_str=max_bucket_str)

    archived_before: Optional[str] = str(archive["archived_before"]) if archive else None
    all_first = bucket_15m_to_iso(norm_rows[0][0]) if norm_rows else ""
    all_last = bucket_15m_to_iso(norm_rows[-1][0]) if norm_rows else ""
    if first_activity_override:
        all_first = min(all_first, first_activity_override) if all_first else first_activity_override
    if last_activity_override:
        all_last = max(all_last, last_activity_override) if all_last else last_activity_override

    collect_15m = granularity in ("15m", "1h")
    collect_1h = granularity == "6h"

    tot_tokens = 0
    tot_output = 0
    tot_calls = 0
    tot_priced = 0
    tot_cost = 0.0
    seen_sessions: Set[Any] = set()

    daily: Dict[str, List[Any]] = {}
    day_sessions: Dict[str, Set[Any]] = {}
    buckets_15m: Dict[str, List[Any]] = {}
    buckets_1h: Dict[str, List[Any]] = {}

    for b, sk, tt, ot, cl, pc, cu in norm_rows:
        if archived_before is not None and b < archived_before:
            continue
        if b > max_bucket_str:
            continue
        if since_bucket is not None and b < since_bucket:
            continue
        if until_bucket is not None and b > until_bucket:
            continue

        tot_tokens += tt
        tot_output += ot
        tot_calls += cl
        tot_priced += pc
        tot_cost += cu
        seen_sessions.add(sk)

        day = b[:10]
        d_acc = daily.get(day)
        if d_acc is None:
            daily[day] = [tt, ot, cl, pc, cu, 0]
            day_sessions[day] = {sk}
        else:
            d_acc[0] += tt
            d_acc[1] += ot
            d_acc[2] += cl
            d_acc[3] += pc
            d_acc[4] += cu
            day_sessions[day].add(sk)

        if collect_15m:
            b_acc = buckets_15m.get(b)
            if b_acc is None:
                buckets_15m[b] = [tt, ot, cl, pc, cu, 1]
            else:
                b_acc[0] += tt
                b_acc[1] += ot
                b_acc[2] += cl
                b_acc[3] += pc
                b_acc[4] += cu
                b_acc[5] += 1
        elif collect_1h:
            h1 = b[:13] + ":00"
            h_acc = buckets_1h.get(h1)
            if h_acc is None:
                buckets_1h[h1] = [tt, ot, cl, pc, cu]
            else:
                h_acc[0] += tt
                h_acc[1] += ot
                h_acc[2] += cl
                h_acc[3] += pc
                h_acc[4] += cu

    for day, sess_set in day_sessions.items():
        daily[day][5] = len(sess_set)

    return {
        "source_id": source_id,
        "harness": harness,
        "harness_label": HARNESS_LABELS[harness],
        "profile_label": validate_profile_label(profile_label) if profile_label else "",
        "host_label": validate_profile_label(host_label) if host_label else "",
        "is_own": True,
        "available": True,
        "reason": None,
        "version_skew": None,
        "generated_at": now_iso,
        "verified_at": now_iso,
        "plugin_version": plugin_version,
        "first_activity": all_first,
        "last_activity": all_last,
        "archive": dict(archive) if archive else None,
        "active_totals": {
            "total_tokens": tot_tokens,
            "output_tokens": tot_output,
            "calls": tot_calls,
            "priced_calls": tot_priced,
            "sessions": len(seen_sessions),
            "cost_usd": tot_cost,
        },
        "daily": daily,
        "buckets_15m": buckets_15m,
        "buckets_1h": buckets_1h,
    }


def _assign_display_labels(sources: List[Dict[str, Any]]) -> bool:
    """Assign smooth single-/multi-profile display_label values in-place. Returns multi_profile."""
    by_harness: Dict[str, List[Dict[str, Any]]] = {h: [] for h in HARNESS_ORDER}
    for s in sources:
        if s.get("reason") == "missing":
            continue
        by_harness[s["harness"]].append(s)

    multi_profile = any(
        len(items) >= 2 or any(bool(s.get("profile_label")) for s in items)
        for items in by_harness.values()
    )

    for h in HARNESS_ORDER:
        items = by_harness[h]
        hlabel = HARNESS_LABELS[h]
        if not items:
            continue
        if len(items) == 1:
            s = items[0]
            pl = s.get("profile_label") or ""
            s["display_label"] = f"{hlabel} ({pl})" if pl else hlabel
            continue

        # Sort deterministically: non-empty first_activity first, then first_activity, then source_id.
        unnamed = [s for s in items if not s.get("profile_label")]
        unnamed.sort(key=lambda s: (s.get("first_activity", "") == "", s.get("first_activity", ""), s.get("source_id", "")))
        for idx, s in enumerate(unnamed, start=1):
            s["display_label"] = f"{hlabel} (Profile {idx})"
        for s in items:
            pl = s.get("profile_label") or ""
            if pl:
                s["display_label"] = f"{hlabel} ({pl})"

    # Disambiguate colliding display labels with ' #<source_id[:4]>'.
    label_counts: Dict[str, int] = {}
    for s in sources:
        if s.get("reason") == "missing":
            continue
        dl = s["display_label"]
        label_counts[dl] = label_counts.get(dl, 0) + 1
    for s in sources:
        if s.get("reason") == "missing":
            continue
        dl = s["display_label"]
        if label_counts.get(dl, 0) > 1:
            sid_prefix = (s.get("source_id") or "")[:4] or "own"
            s["display_label"] = f"{dl} #{sid_prefix}"

    return multi_profile


def _finalize_totals(
    total_tokens: int,
    output_tokens: int,
    calls: int,
    priced_calls: int,
    sessions: int,
    cost_usd: float,
) -> Dict[str, Any]:
    unpriced_calls = max(0, calls - priced_calls)
    return {
        "total_tokens": int(total_tokens),
        "output_tokens": int(output_tokens),
        "calls": int(calls),
        "priced_calls": int(priced_calls),
        "unpriced_calls": int(unpriced_calls),
        "pricing_complete": unpriced_calls == 0,
        "sessions": int(sessions),
        "cost_usd": round(cost_usd, 6) if priced_calls > 0 else None,
    }


def _compute_streaks(parsed_dates: Sequence[date], today_utc: date) -> Tuple[int, int]:
    """Return (current_streak_days, longest_streak_days) for sorted UTC dates."""
    longest_streak = 0
    run = 0
    prev_d: Optional[date] = None
    for d_obj in parsed_dates:
        if prev_d is not None and (d_obj - prev_d).days == 1:
            run += 1
        else:
            run = 1
        if run > longest_streak:
            longest_streak = run
        prev_d = d_obj

    date_set = set(parsed_dates)
    current_streak = 0
    cursor = today_utc if today_utc in date_set else (today_utc - timedelta(days=1))
    while cursor in date_set:
        current_streak += 1
        cursor -= timedelta(days=1)
    return current_streak, longest_streak


def _compute_source_activity_summary(
    daily_map: Mapping[str, Any],
    until_date: date,
) -> Dict[str, Any]:
    """Build per-source active_days, UTC streaks, and peak_day for UI filtering."""
    parsed_dates: List[date] = []
    peak_day: Optional[Dict[str, Any]] = None
    for dstr in sorted(daily_map.keys()):
        d_obj = _parse_date_utc(dstr)
        if d_obj is None:
            continue
        parsed_dates.append(d_obj)
        vals = daily_map[dstr]
        tok = int(vals[0])
        if peak_day is None or (tok, dstr) > (peak_day["tokens"], peak_day["date"]):
            peak_day = {"date": dstr, "tokens": tok}
    current_streak, longest_streak = _compute_streaks(parsed_dates, until_date)
    return {
        "active_days": len(parsed_dates),
        "current_streak_days": current_streak,
        "longest_streak_days": longest_streak,
        "peak_day": peak_day,
    }


def _compute_weekly_series(
    daily_combined: Mapping[str, Dict[str, Any]],
    *,
    since_dt: Optional[datetime],
    until_dt: datetime,
    window_mode: str,
    active_sources: int,
    archived_before_dates: Sequence[date],
) -> List[Dict[str, Any]]:
    if not daily_combined:
        return []
    until_utc = _as_utc(until_dt)
    since_utc = _as_utc(since_dt) if since_dt is not None else None
    is_all = window_mode == "all" or since_utc is None
    if not is_all and since_utc is not None:
        if (until_utc - since_utc) <= timedelta(days=7):
            return []

    until_day = until_utc.date()
    until_iso = until_day.isocalendar()
    until_monday = date.fromisocalendar(until_iso[0], until_iso[1], 1)
    earliest_allowed_monday = until_monday - timedelta(weeks=7)

    if is_all:
        first_active_day = date.fromisoformat(min(daily_combined.keys()))
        f_iso = first_active_day.isocalendar()
        first_monday = date.fromisocalendar(f_iso[0], f_iso[1], 1)
        start_monday = max(first_monday, earliest_allowed_monday)
    else:
        assert since_utc is not None
        since_day = since_utc.date()
        s_iso = since_day.isocalendar()
        since_monday = date.fromisocalendar(s_iso[0], s_iso[1], 1)
        start_monday = max(since_monday, earliest_allowed_monday)

    if start_monday > until_monday:
        return []

    # Group daily_combined entries by their UTC ISO week Monday.
    week_buckets: Dict[date, Dict[str, Any]] = {}
    for dstr, dval in daily_combined.items():
        d_obj = date.fromisoformat(dstr)
        iso_y, iso_w, _ = d_obj.isocalendar()
        mon = date.fromisocalendar(iso_y, iso_w, 1)
        if mon < start_monday or mon > until_monday:
            continue
        wb = week_buckets.setdefault(
            mon,
            {
                "tokens": 0,
                "output_tokens": 0,
                "calls": 0,
                "priced_calls": 0,
                "unpriced_calls": 0,
                "cost_usd": 0.0,
                "active_days": 0,
                "by_source": {},
            },
        )
        wb["tokens"] += dval["tokens"]
        wb["output_tokens"] += dval["output_tokens"]
        wb["calls"] += dval["calls"]
        wb["priced_calls"] += dval["priced_calls"]
        wb["unpriced_calls"] += dval["unpriced_calls"]
        if dval["priced_calls"] > 0:
            wb["cost_usd"] += dval["cost_usd_raw"]
        wb["active_days"] += 1
        for sk, sv in dval["by_source"].items():
            wb["by_source"][sk] = wb["by_source"].get(sk, 0) + sv

    series: List[Dict[str, Any]] = []
    cur = start_monday
    while cur <= until_monday:
        iso_y, iso_w, _ = cur.isocalendar()
        sun = cur + timedelta(days=6)
        wb = week_buckets.get(cur)
        partial = False
        if not is_all and since_utc is not None and cur == start_monday:
            mon_start = datetime(cur.year, cur.month, cur.day, tzinfo=timezone.utc)
            if since_utc > mon_start:
                partial = True
        if cur == until_monday:
            next_mon = datetime(
                (sun + timedelta(days=1)).year,
                (sun + timedelta(days=1)).month,
                (sun + timedelta(days=1)).day,
                tzinfo=timezone.utc,
            )
            if until_utc < next_mon:
                partial = True
        # Kept apart from archive clipping so the UI can work out "partial" for
        # one source without inheriting another source's archive cutoff.
        edge_partial = partial
        for ab_d in archived_before_dates:
            if cur < ab_d:
                partial = True

        entry: Dict[str, Any] = {
            "week": f"{iso_y:04d}-W{iso_w:02d}",
            "start_date": cur.isoformat(),
            "end_date": sun.isoformat(),
            "tokens": wb["tokens"] if wb else 0,
            "output_tokens": wb["output_tokens"] if wb else 0,
            "calls": wb["calls"] if wb else 0,
            "priced_calls": wb["priced_calls"] if wb else 0,
            "unpriced_calls": wb["unpriced_calls"] if wb else 0,
            "cost_usd": round(wb["cost_usd"], 6) if (wb and wb["priced_calls"] > 0) else None,
            "active_days": wb["active_days"] if wb else 0,
            "partial": partial,
            "edge_partial": edge_partial,
        }
        if active_sources > 1 and wb:
            sparse = {k: v for k, v in wb["by_source"].items() if v > 0}
            if sparse:
                entry["by_source"] = sparse
        series.append(entry)
        cur += timedelta(days=7)

    return series


def combine(
    sources: Sequence[Mapping[str, Any]],
    *,
    since_dt: Optional[datetime],
    until_dt: datetime,
    granularity: str,
    now: Optional[datetime] = None,
    window_mode: str = "all",
    export_status: Optional[Mapping[str, Any]] = None,
    read_warning: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate live own-profile + peer rollup sources into the unified report block."""
    now_dt = _as_utc(now)
    until_utc = _as_utc(until_dt)
    is_all = window_mode == "all" or since_dt is None

    if is_all:
        since_bucket: Optional[str] = None
        until_bucket: Optional[str] = None
        effective_window: Dict[str, Optional[str]] = {
            "start_utc": None,
            "end_utc_exclusive": None,
        }
        requested_window: Dict[str, Optional[str]] = {
            "start_utc": None,
            "end_utc": format_utc_iso(until_utc),
        }
        stale_threshold = STALE_LONG_WINDOW_SECONDS
    else:
        assert since_dt is not None
        since_utc = _as_utc(since_dt)
        since_bucket = floor_bucket_15m(since_utc)
        until_bucket = floor_bucket_15m(until_utc)
        end_excl = bucket_15m_to_datetime(until_bucket) + timedelta(minutes=15)
        effective_window = {
            "start_utc": bucket_15m_to_iso(since_bucket),
            "end_utc_exclusive": format_utc_iso(end_excl),
        }
        requested_window = {
            "start_utc": format_utc_iso(since_utc),
            "end_utc": format_utc_iso(until_utc),
        }
        span_seconds = (until_utc - since_utc).total_seconds()
        stale_threshold = STALE_SHORT_WINDOW_SECONDS if span_seconds <= 24 * 3600 else STALE_LONG_WINDOW_SECONDS

    # Copy input sources and insert neutral 'missing' placeholders for absent base harnesses.
    working: List[Dict[str, Any]] = [dict(s) for s in sources]
    present_harnesses = {s["harness"] for s in working if s.get("harness") in HARNESS_LABELS}
    missing_harnesses: List[str] = []
    for h in HARNESS_ORDER:
        if h not in present_harnesses:
            missing_harnesses.append(h)
            working.append(
                {
                    "source_id": "",
                    "harness": h,
                    "harness_label": HARNESS_LABELS[h],
                    "profile_label": "",
                    "host_label": "",
                    "display_label": HARNESS_LABELS[h],
                    "is_own": False,
                    "available": False,
                    "reason": "missing",
                    "version_skew": None,
                    "generated_at": None,
                    "verified_at": None,
                    "plugin_version": None,
                    "first_activity": "",
                    "last_activity": "",
                    "archive": None,
                    "active_totals": None,
                    "daily": {},
                    "buckets_15m": {},
                    "buckets_1h": {},
                }
            )

    # Order deterministically: harness order, own source first, then first_activity/source_id.
    harness_rank = {h: idx for idx, h in enumerate(HARNESS_ORDER)}
    working.sort(
        key=lambda s: (
            harness_rank.get(s["harness"], 99),
            0 if s.get("is_own") else 1,
            1 if s.get("reason") == "missing" else 0,
            s.get("first_activity", "") == "",
            s.get("first_activity", ""),
            s.get("source_id", ""),
        )
    )

    multi_profile = _assign_display_labels(working)

    # Assign stable integer indices (0..K-1) used as sparse keys in by_source.
    for idx, s in enumerate(working):
        s["index"] = idx

    active_sources = sum(1 for s in working if s.get("available"))

    comb_tt = 0
    comb_ot = 0
    comb_cl = 0
    comb_pc = 0
    comb_sess = 0
    comb_cost = 0.0

    daily_combined: Dict[str, Dict[str, Any]] = {}
    buckets_15m_combined: Dict[str, Dict[str, Any]] = {}
    buckets_1h_combined: Dict[str, Dict[str, Any]] = {}

    error_sources: List[Dict[str, Any]] = []
    stale_sources: List[str] = []
    has_archived_history = False
    archived_before_list: List[str] = []
    archived_before_dates: List[date] = []
    any_clipped = False

    output_sources: List[Dict[str, Any]] = []
    for s in working:
        idx_str = str(s["index"])
        available = bool(s.get("available"))
        archive = s.get("archive")
        ab_str: Optional[str] = str(archive["archived_before"]) if (archive and archive.get("archived_before")) else None
        clipped = False
        if ab_str is not None:
            has_archived_history = True
            archived_before_list.append(ab_str)
            ab_date = _parse_date_utc(ab_str)
            if ab_date is not None:
                archived_before_dates.append(ab_date)
            if not is_all and since_bucket is not None and since_bucket[:10] < ab_str:
                clipped = True
                any_clipped = True

        age_seconds: Optional[int] = None
        stale = False
        evictable_stale = False
        ver_iso = s.get("verified_at")
        if available and isinstance(ver_iso, str):
            ver_dt = _parse_iso_utc(ver_iso)
            if ver_dt is not None:
                age_seconds = max(0, int((now_dt - ver_dt).total_seconds()))
                if not s.get("is_own"):
                    if age_seconds > stale_threshold:
                        stale = True
                        stale_sources.append(s["display_label"])
                    if age_seconds > EVICTABLE_STALE_SECONDS:
                        evictable_stale = True

        src_totals: Optional[Dict[str, Any]] = None
        src_activity: Optional[Dict[str, Any]] = None
        if available:
            at = s.get("active_totals") or {}
            s_tt = int(at.get("total_tokens", 0))
            s_ot = int(at.get("output_tokens", 0))
            s_cl = int(at.get("calls", 0))
            s_pc = int(at.get("priced_calls", 0))
            s_sess = int(at.get("sessions", 0))
            s_cost = float(at.get("cost_usd", 0.0))

            if is_all and archive:
                s_tt += int(archive.get("archived_total_tokens", 0))
                s_ot += int(archive.get("archived_output_tokens", 0))
                s_cl += int(archive.get("archived_calls", 0))
                s_pc += int(archive.get("archived_priced_calls", 0))
                s_sess += int(archive.get("archived_sessions", 0))
                s_cost += float(archive.get("archived_cost_usd", 0.0))

            src_totals = _finalize_totals(s_tt, s_ot, s_cl, s_pc, s_sess, s_cost)
            src_activity = _compute_source_activity_summary(s.get("daily") or {}, until_utc.date())
            comb_tt += s_tt
            comb_ot += s_ot
            comb_cl += s_cl
            comb_pc += s_pc
            comb_sess += s_sess
            comb_cost += s_cost

            # Merge daily.
            for dstr, vals in (s.get("daily") or {}).items():
                tt, ot, cl, pc, cu, dsess = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
                dc = daily_combined.get(dstr)
                if dc is None:
                    dc = {
                        "tokens": 0,
                        "output_tokens": 0,
                        "calls": 0,
                        "priced_calls": 0,
                        "unpriced_calls": 0,
                        "sessions": 0,
                        "cost_usd_raw": 0.0,
                        "by_source": {},
                    }
                    daily_combined[dstr] = dc
                dc["tokens"] += tt
                dc["output_tokens"] += ot
                dc["calls"] += cl
                dc["priced_calls"] += pc
                dc["unpriced_calls"] += max(0, cl - pc)
                dc["sessions"] += dsess
                dc["cost_usd_raw"] += cu
                if tt > 0:
                    dc["by_source"][idx_str] = dc["by_source"].get(idx_str, 0) + tt

            # Merge bucket series.
            if granularity in ("15m", "1h"):
                for bkey, vals in (s.get("buckets_15m") or {}).items():
                    tt, ot, cl, pc, cu, bsess = vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]
                    bc = buckets_15m_combined.get(bkey)
                    if bc is None:
                        bc = {
                            "tokens": 0,
                            "output_tokens": 0,
                            "calls": 0,
                            "priced_calls": 0,
                            "unpriced_calls": 0,
                            "sessions": 0,
                            "cost_usd_raw": 0.0,
                            "by_source": {},
                        }
                        buckets_15m_combined[bkey] = bc
                    bc["tokens"] += tt
                    bc["output_tokens"] += ot
                    bc["calls"] += cl
                    bc["priced_calls"] += pc
                    bc["unpriced_calls"] += max(0, cl - pc)
                    bc["sessions"] += bsess
                    bc["cost_usd_raw"] += cu
                    if tt > 0:
                        bc["by_source"][idx_str] = bc["by_source"].get(idx_str, 0) + tt
            elif granularity == "6h":
                for hkey, vals in (s.get("buckets_1h") or {}).items():
                    tt, ot, cl, pc, cu = vals[0], vals[1], vals[2], vals[3], vals[4]
                    hc = buckets_1h_combined.get(hkey)
                    if hc is None:
                        hc = {
                            "tokens": 0,
                            "output_tokens": 0,
                            "calls": 0,
                            "priced_calls": 0,
                            "unpriced_calls": 0,
                            "cost_usd_raw": 0.0,
                            "by_source": {},
                        }
                        buckets_1h_combined[hkey] = hc
                    hc["tokens"] += tt
                    hc["output_tokens"] += ot
                    hc["calls"] += cl
                    hc["priced_calls"] += pc
                    hc["unpriced_calls"] += max(0, cl - pc)
                    hc["cost_usd_raw"] += cu
                    if tt > 0:
                        hc["by_source"][idx_str] = hc["by_source"].get(idx_str, 0) + tt
        elif s.get("reason") != "missing":
            error_sources.append(
                {
                    "harness": s["harness"],
                    "source_id": s["source_id"],
                    "display_label": s["display_label"],
                    "reason": s.get("reason"),
                    "version_skew": s.get("version_skew"),
                }
            )

        output_sources.append(
            {
                "index": s["index"],
                "source_id": s["source_id"],
                "harness": s["harness"],
                "harness_label": s["harness_label"],
                "profile_label": s.get("profile_label") or "",
                "display_label": s["display_label"],
                "is_own": bool(s.get("is_own")),
                "available": available,
                "reason": s.get("reason"),
                "version_skew": s.get("version_skew"),
                "generated_at": s.get("generated_at"),
                "verified_at": s.get("verified_at"),
                "age_seconds": age_seconds,
                "stale": stale,
                "evictable_stale": evictable_stale,
                "plugin_version": s.get("plugin_version"),
                "last_activity": s.get("last_activity") or "",
                "has_archived_history": ab_str is not None,
                "archived_before": ab_str,
                "clipped_at_archived_before": clipped,
                "totals": src_totals,
                "activity": src_activity,
            }
        )

    # Build daily_series and UTC streaks anchored at until_utc.date().
    sorted_days = sorted(daily_combined.keys())
    parsed_dates: List[date] = []
    full_daily_series: List[Dict[str, Any]] = []
    peak_day: Optional[Dict[str, Any]] = None

    for dstr in sorted_days:
        d_obj = _parse_date_utc(dstr)
        if d_obj is None:
            continue
        parsed_dates.append(d_obj)
        dc = daily_combined[dstr]
        entry: Dict[str, Any] = {
            "date": dstr,
            "tokens": dc["tokens"],
            "output_tokens": dc["output_tokens"],
            "calls": dc["calls"],
            "priced_calls": dc["priced_calls"],
            "unpriced_calls": dc["unpriced_calls"],
            "sessions": dc["sessions"],
            "cost_usd": round(dc["cost_usd_raw"], 6) if dc["priced_calls"] > 0 else None,
        }
        if active_sources > 1 and dc["by_source"]:
            entry["by_source"] = dict(dc["by_source"])
        full_daily_series.append(entry)
        if peak_day is None or (entry["tokens"], entry["date"]) > (peak_day["tokens"], peak_day["date"]):
            peak_day = entry

    current_streak, longest_streak = _compute_streaks(parsed_dates, until_utc.date())

    # Build bucket_series according to granularity.
    bucket_series: List[Dict[str, Any]] = []
    if granularity in ("15m", "1h"):
        for bkey in sorted(buckets_15m_combined.keys()):
            bc = buckets_15m_combined[bkey]
            b_entry: Dict[str, Any] = {
                "start": bucket_15m_to_iso(bkey),
                "tokens": bc["tokens"],
                "output_tokens": bc["output_tokens"],
                "calls": bc["calls"],
                "priced_calls": bc["priced_calls"],
                "unpriced_calls": bc["unpriced_calls"],
                "sessions": bc["sessions"],
                "cost_usd": round(bc["cost_usd_raw"], 6) if bc["priced_calls"] > 0 else None,
            }
            if active_sources > 1 and bc["by_source"]:
                b_entry["by_source"] = dict(bc["by_source"])
            bucket_series.append(b_entry)
    elif granularity == "6h":
        for hkey in sorted(buckets_1h_combined.keys()):
            hc = buckets_1h_combined[hkey]
            h_entry: Dict[str, Any] = {
                "start": bucket_15m_to_iso(hkey),
                "tokens": hc["tokens"],
                "output_tokens": hc["output_tokens"],
                "calls": hc["calls"],
                "priced_calls": hc["priced_calls"],
                "unpriced_calls": hc["unpriced_calls"],
                # Sessions are intentionally omitted on merged 1h/6h unified slots.
                "cost_usd": round(hc["cost_usd_raw"], 6) if hc["priced_calls"] > 0 else None,
            }
            if active_sources > 1 and hc["by_source"]:
                h_entry["by_source"] = dict(hc["by_source"])
            bucket_series.append(h_entry)

    weekly_series = _compute_weekly_series(
        daily_combined,
        since_dt=since_dt,
        until_dt=until_utc,
        window_mode=window_mode,
        active_sources=active_sources,
        archived_before_dates=archived_before_dates,
    )

    archived_before_min = min(archived_before_list) if archived_before_list else None
    export_block = dict(export_status) if export_status else {
        "status": "read_only",
        "error": None,
        "warning": None,
        "rollup_dir": None,
        "own_source_id": "",
        "xdg_data_home_active": False,
        "rollup_dir_env_active": False,
    }
    if read_warning:
        existing_w = export_block.get("warning")
        if not existing_w:
            export_block["warning"] = read_warning
        elif read_warning not in str(existing_w):
            export_block["warning"] = f"{existing_w} {read_warning}"

    return {
        "requested_window": requested_window,
        "effective_window": effective_window,
        "sources": output_sources,
        "coverage": {
            "active_sources": active_sources,
            "multi_profile": multi_profile,
            "missing_harnesses": missing_harnesses,
            "error_sources": error_sources,
            "stale_sources": stale_sources,
            "has_archived_history": has_archived_history,
            "archived_before_min": archived_before_min,
            "clipped_at_archived_before": any_clipped,
        },
        "export": export_block,
        "combined_totals": _finalize_totals(comb_tt, comb_ot, comb_cl, comb_pc, comb_sess, comb_cost),
        "activity": {
            "active_days": len(full_daily_series),
            "current_streak_days": current_streak,
            "longest_streak_days": longest_streak,
            "peak_day": peak_day,
            "daily_series": full_daily_series[-MAX_HEATMAP_DAYS:],
            "granularity": granularity,
            "bucket_series": bucket_series,
            "clipped_at_archived_before": any_clipped or (is_all and has_archived_history),
        },
        "weekly_series": weekly_series,
    }
