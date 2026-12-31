#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Persistent user preferences, per-profile host config, and hooks/statusLine sync for Antigravity."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import unified_rollup  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

PLUGIN_VERSION = "1.7.0"

DEFAULT_APP_DATA_SUBDIRS: Tuple[str, ...] = (
    "antigravity-cli",
    "antigravity",
    "antigravity-ide",
)

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "show_sidebar_entrypoint": True,
    "precision_speed_hooks": False,
    "agy_statusline": False,
}

DEFAULT_PROMPT_EXCERPT_POLICY: Dict[str, Any] = {
    "enabled": False,
    "scope": "none",
    "conversation_id": None,
    "transcript_root": None,
    "visibility": "none",
    "allow_export": False,
}

ALLOWED_PREF_KEYS = frozenset(DEFAULT_PREFERENCES.keys())
SECURITY_SETTING_KEYS = frozenset({"prompt_excerpt_policy", "unified_rollup", "profile_label"})
HOST_CONFIG_KEYS = frozenset(
    {"disable_quota", "cli_bin", "cli_settings_path", "disable_self_update", "model_catalog"}
)
LOCK_FILENAME = ".settings.lock"
HOOK_NAME = "token-usage-speed"
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"

MAX_PREFS_BYTES = 256 * 1024
MAX_HOST_CONFIG_BYTES = 64 * 1024
MAX_SETTINGS_BYTES = 4 * 1024 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n"})
_VALID_EXCERPT_SCOPES = frozenset({"none", "conversation", "all_local"})
_VALID_EXCERPT_VISIBILITIES = frozenset({"none", "model", "app_only"})
_EXCERPT_POLICY_KEYS = frozenset(DEFAULT_PROMPT_EXCERPT_POLICY.keys())
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


def parse_bool_value(value: Any) -> bool:
    """Parse a boolean or common string representation into a bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in _TRUE_STRINGS:
            return True
        if norm in _FALSE_STRINGS:
            return False
    raise ValueError(f"Expected boolean value (true/false), got {value!r}")


def env_flag(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    environ = env if env is not None else os.environ
    raw = environ.get(name)
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return parse_bool_value(raw)
    except ValueError:
        return False


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    return unified_rollup._is_reparse_or_symlink(st)


def _resolve_home_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the user home directory portably across POSIX and Windows."""
    environ = env if env is not None else os.environ
    home = environ.get("HOME")
    if isinstance(home, str) and home.strip():
        return Path(home.strip())
    userprofile = environ.get("USERPROFILE")
    if isinstance(userprofile, str) and userprofile.strip():
        return Path(userprofile.strip())
    homedrive = environ.get("HOMEDRIVE")
    homepath = environ.get("HOMEPATH")
    if isinstance(homedrive, str) and isinstance(homepath, str) and homedrive.strip() and homepath.strip():
        return Path(homedrive.strip() + homepath.strip())
    return Path.home()


def _expand_abs_path(raw: str, env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Validate and expand an absolute path (manual ~ against env home; rejects ${}, control chars, UNC, relative paths)."""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or "${" in val or len(val) > 1024 or unified_rollup._has_unsafe_path_chars(val):
        return None
    home_str = str(_resolve_home_dir(env=env))
    if val == "~":
        expanded = home_str
    elif val.startswith("~/") or val.startswith("~\\"):
        rest = val[2:]
        if rest.startswith(("/", "\\")):
            return None
        expanded = os.path.join(home_str, rest)
    elif val.startswith("~"):
        return None
    else:
        expanded = val
    if not unified_rollup._is_strict_abs_path(expanded):
        return None
    return Path(os.path.abspath(expanded))


def _has_symlink_component(path: Path, *, allow_user_ancestor_symlinks: bool = False) -> bool:
    """Return True if path (or an untrusted ancestor) is a symlink/reparse point.

    The target leaf itself must NEVER be a symlink/reparse point.
    Root-owned OS symlinks (e.g. /tmp -> /private/tmp, including when uid == 0)
    and top-level unmapped-userns OS symlinks are allowed on ancestors.
    When allow_user_ancestor_symlinks=True (for default settings.json under
    dotfile managers like Stow/chezmoi), current-user-owned ancestor symlinks
    are also permitted.
    """
    abs_p = os.path.abspath(str(path))
    parts: List[str] = []
    cur = abs_p
    while cur:
        parts.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    parts.reverse()
    is_posix = hasattr(os, "getuid")
    overflow_uid = unified_rollup._get_unmapped_overflow_uid() if is_posix else None
    cur_uid = os.getuid() if is_posix else -1
    for idx, comp in enumerate(parts):
        try:
            st = os.lstat(comp)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if _is_reparse_or_symlink(st):
            if idx == len(parts) - 1:
                return True
            if not is_posix:
                return True
            allowed_anc = (
                st.st_uid == 0
                or (
                    overflow_uid is not None
                    and st.st_uid == overflow_uid
                    and unified_rollup._is_overflow_symlink_allowed(comp)
                )
                or (allow_user_ancestor_symlinks and st.st_uid == cur_uid)
            )
            if not allowed_anc:
                return True
    return False


def get_plugin_root(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the plugin root directory."""
    if plugin_root is not None:
        return Path(plugin_root).expanduser().resolve()
    environ = env if env is not None else os.environ
    env_root = environ.get("PLUGIN_ROOT")
    if isinstance(env_root, str) and env_root.strip():
        return Path(env_root.strip()).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def get_plugin_data_dir(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Return validated absolute $PLUGIN_DATA if set, else None."""
    environ = env if env is not None else os.environ
    raw = environ.get("PLUGIN_DATA")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return _expand_abs_path(raw, env=environ)


def _default_agy_canonical_roots(env: Optional[Mapping[str, str]] = None) -> Tuple[str, ...]:
    """Return canonical paths of the 3 built-in default surfaces under ~/.gemini.

    Resolves ~/.gemini itself (supporting dotfile-managed ~/.gemini symlinks)
    without following symlinked child directories escaping ~/.gemini.
    """
    home = _resolve_home_dir(env=env)
    gemini_real = os.path.realpath(str(home / ".gemini"))
    return tuple(
        os.path.normcase(os.path.join(gemini_real, sub))
        for sub in DEFAULT_APP_DATA_SUBDIRS
    )


def _is_in_default_agy_roots(candidate: Path, env: Optional[Mapping[str, str]] = None) -> bool:
    cand_norm = os.path.normcase(os.path.realpath(str(candidate)))
    return cand_norm in _default_agy_canonical_roots(env=env)


def _is_forbidden_profile_root(root: Path, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True for shared directories that can't be one profile's root.

    These are /, /tmp, /private/tmp, $HOME, ~/.gemini, and any other ancestor of
    the built-in default surfaces.
    """
    root_abs = os.path.abspath(str(root))
    root_real_raw = os.path.realpath(root_abs)
    root_real = os.path.normcase(root_real_raw)
    for path in (root_abs, root_real_raw):
        if path == os.path.dirname(path) or path in ("/tmp", "/private/tmp"):
            return True
    home = _resolve_home_dir(env=env)
    if root_real in (
        os.path.normcase(os.path.realpath(str(home))),
        os.path.normcase(os.path.realpath(str(home / ".gemini"))),
    ):
        return True
    return any(
        def_root != root_real and def_root.startswith(root_real.rstrip(os.sep) + os.sep)
        for def_root in _default_agy_canonical_roots(env=env)
    )


def _env_app_data_dir(env: Mapping[str, str]) -> Tuple[bool, Optional[Path]]:
    """Return (is_set, validated path or None) for ANTIGRAVITY_APP_DATA_DIR."""
    raw = env.get("ANTIGRAVITY_APP_DATA_DIR")
    if not isinstance(raw, str) or not raw.strip():
        return False, None
    path = _expand_abs_path(raw, env=env)
    if path is None or _is_forbidden_profile_root(path, env=env):
        return True, None
    return True, path


def derive_plugin_data_app_root_status(
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, Optional[Path]]:
    """Classify $PLUGIN_DATA into ('not_profile_shaped', None), ('valid_root', Path), or ('rejected_root', None).

    Returns ('not_profile_shaped', None) when PLUGIN_DATA is unset or its parent
    is not named 'plugin_data'.  When PLUGIN_DATA IS profile-shaped
    (<root>/plugin_data/<plugin>), validates that none of PLUGIN_DATA/parent/
    grandparent are symlinks or Windows link reparse points, grandparent is a
    directory with safe owner/mode (UPG 0775 allowed on POSIX), and grandparent
    (both abs and realpath) is distinct from '/', $HOME, $HOME/.gemini, /tmp,
    /private/tmp, and any strict ancestor of DEFAULT_APP_DATA_SUBDIRS.
    """
    environ = env if env is not None else os.environ
    raw_pd = environ.get("PLUGIN_DATA")
    if isinstance(raw_pd, str) and raw_pd.strip():
        plugin_data = _expand_abs_path(raw_pd, env=environ)
        if plugin_data is None:
            return "rejected_root", None
    else:
        return "not_profile_shaped", None

    parent = plugin_data.parent
    if parent.name != "plugin_data":
        return "not_profile_shaped", None
    grandparent = parent.parent

    for p in (plugin_data, parent, grandparent):
        try:
            st = os.lstat(str(p))
        except FileNotFoundError:
            continue
        except OSError:
            return "rejected_root", None
        if _is_reparse_or_symlink(st):
            return "rejected_root", None
        if p == grandparent:
            if not stat.S_ISDIR(st.st_mode):
                return "rejected_root", None
            if hasattr(os, "getuid"):
                if st.st_uid != os.getuid() or not unified_rollup.is_safe_posix_mode(st):
                    return "rejected_root", None

    if _is_forbidden_profile_root(grandparent, env=environ):
        return "rejected_root", None
    return "valid_root", Path(os.path.abspath(str(grandparent)))


def derive_plugin_data_app_root(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Derive the Antigravity-compatible profile root from $PLUGIN_DATA (<root>/plugin_data/<plugin>)."""
    _status, root = derive_plugin_data_app_root_status(env=env)
    return root


# Stands in for a directory when a profile variable is invalid. Nothing can be
# created or read below the null device, so code that forgets to check
# get_profile_isolation_warning() fails instead of using the default profile.
_INVALID_PROFILE_DIR = Path(os.path.abspath(os.devnull)) / "token-usage-invalid-profile"


def get_profile_isolation_warning(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return a fail-closed warning if profile env vars are malformed or rejected."""
    environ = env if env is not None else os.environ
    env_app_set, env_app = _env_app_data_dir(environ)
    if env_app_set and env_app is None:
        return (
            "ANTIGRAVITY_APP_DATA_DIR is not a safe absolute path to one profile's directory, so "
            "token-usage can't tell which profile this is and won't fall back to the default one. "
            "Set it to an absolute path or unset it."
        )
    status, _derived = derive_plugin_data_app_root_status(env=environ)
    if status == "rejected_root":
        return (
            "PLUGIN_DATA is not a safe absolute path inside one profile's directory, so "
            "token-usage can't tell which profile this is and won't fall back to the default one. "
            "Set it to an absolute path or unset it."
        )
    return None


def require_valid_profile(env: Optional[Mapping[str, str]] = None) -> None:
    """Raise ValueError if a profile variable is invalid."""
    warning = get_profile_isolation_warning(env=env)
    if warning is not None:
        raise ValueError(warning)


def env_for_config_dir(app_data_dir: str, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return env retargeted at the profile an --app-data-dir option names."""
    environ = dict(env if env is not None else os.environ)
    root = _expand_abs_path(app_data_dir, env=environ)
    if root is None:
        raise ValueError(f"--app-data-dir must be a safe absolute path (got {app_data_dir!r}).")
    current = get_isolated_profile_root(env=environ)
    if (
        os.path.realpath(str(root)) == os.path.realpath(str(current))
        if current is not None
        else is_default_agy_profile(env=environ) and _is_in_default_agy_roots(root, env=environ)
    ):
        return environ
    environ["ANTIGRAVITY_APP_DATA_DIR"] = str(root)
    # An inherited state directory belongs to another profile.
    environ.pop("PLUGIN_DATA", None)
    return environ


def is_default_agy_profile(
    env: Optional[Mapping[str, str]] = None,
    *,
    app_data_dir: Optional[str] = None,
) -> bool:
    """Return True if this invocation targets the unified 3-surface default Antigravity profile."""
    if app_data_dir is not None:
        return False
    environ = env if env is not None else os.environ
    env_app_set, env_app = _env_app_data_dir(environ)
    if env_app_set and (env_app is None or not _is_in_default_agy_roots(env_app, env=environ)):
        return False
    status, derived = derive_plugin_data_app_root_status(env=environ)
    if status == "rejected_root":
        return False
    if derived is not None and not _is_in_default_agy_roots(derived, env=environ):
        return False
    return True


def get_isolated_profile_root(
    env: Optional[Mapping[str, str]] = None,
    *,
    app_data_dir: Optional[str] = None,
) -> Optional[Path]:
    """Return the single isolated profile root when running outside the unified default profile.

    Returns None (fail closed) on invalid/relative/${...} ANTIGRAVITY_APP_DATA_DIR
    or rejected PLUGIN_DATA roots so callers never read preferences or scan under cwd.
    """
    if app_data_dir is not None:
        return _expand_abs_path(app_data_dir, env=env)
    environ = env if env is not None else os.environ
    env_app_set, env_app = _env_app_data_dir(environ)
    if env_app_set:
        if env_app is None:
            return None
        if not _is_in_default_agy_roots(env_app, env=environ):
            return env_app
    status, derived = derive_plugin_data_app_root_status(env=environ)
    if status == "rejected_root":
        return None
    if derived is not None and not _is_in_default_agy_roots(derived, env=environ):
        return derived
    return None


def get_default_state_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the unified 3-surface default Antigravity state dir (~/.gemini/config/token-usage)."""
    return _resolve_home_dir(env=env) / ".gemini" / "config" / "token-usage"


def get_state_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the active profile's persistent state directory.

    - Unified default Antigravity profile (Desktop / CLI / IDE):
      ~/.gemini/config/token-usage/
    - Alternate isolated profile: $PLUGIN_DATA (typically <root>/plugin_data/token-usage),
      or <ANTIGRAVITY_APP_DATA_DIR>/plugin_data/token-usage when PLUGIN_DATA is unset.
    - Explicit non-surface $PLUGIN_DATA (e.g. test override not under a built-in
      default surface): honored directly.
    - Invalid profile variables: an unusable path, never the default profile's.
    """
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return _INVALID_PROFILE_DIR
    plugin_data = get_plugin_data_dir(env=environ)
    status, _derived = derive_plugin_data_app_root_status(env=environ)

    if is_default_agy_profile(env=environ):
        # Honor an explicit test PLUGIN_DATA that is NOT under one of the 3 built-in default surfaces.
        if plugin_data is not None and status == "not_profile_shaped":
            return plugin_data
        return get_default_state_dir(env=environ)

    if status != "rejected_root" and plugin_data is not None:
        return plugin_data
    iso_root = get_isolated_profile_root(env=environ)
    if iso_root is not None:
        candidate = iso_root / "plugin_data" / "token-usage"
        if os.path.isabs(str(candidate)):
            return candidate
    return _INVALID_PROFILE_DIR


def get_profile_canonical_root(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return the canonical root string used to derive this profile's unified rollup source_id."""
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return None
    plugin_data = get_plugin_data_dir(env=environ)
    status, _derived = derive_plugin_data_app_root_status(env=environ)
    if is_default_agy_profile(env=environ):
        base = unified_rollup.default_agy_canonical_root(env=environ)
        if base is None:
            return None
        if plugin_data is not None and status == "not_profile_shaped":
            pd_norm = unified_rollup.canonicalize_root(plugin_data, env=environ)
            def_norm = unified_rollup.canonicalize_root(get_default_state_dir(env=environ), env=environ)
            if pd_norm != def_norm:
                return f"{base}\0plugin_data={pd_norm}"
        return base
    iso_root = get_isolated_profile_root(env=environ)
    if iso_root is None:
        return None
    iso_norm = unified_rollup.canonicalize_root(iso_root, env=environ)
    if plugin_data is not None and status == "not_profile_shaped":
        pd_norm = unified_rollup.canonicalize_root(plugin_data, env=environ)
        std_pd_norm = unified_rollup.canonicalize_root(iso_root / "plugin_data" / "token-usage", env=environ)
        if pd_norm != std_pd_norm:
            return f"{iso_norm}\0plugin_data={pd_norm}"
    return iso_norm


def get_reports_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the only directory --output may write to. It holds no plugin state."""
    return get_state_dir(env=env) / "reports"


def get_preferences_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the persistent preferences.json path."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_PREFS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    return get_state_dir(env=environ) / "preferences.json"


def get_host_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the CLI-managed per-profile host.json path."""
    return get_state_dir(env=env) / "host.json"


def get_telemetry_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the directory for Tier 2 precision hook telemetry JSONL files."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_TELEMETRY_DIR")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    return get_state_dir(env=environ) / "telemetry"


# ---------------------------------------------------------------------------
# Per-profile host.json (read-time hardening & CLI writer)
# ---------------------------------------------------------------------------


def _validate_cli_bin_value(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("cli_bin must be a non-empty absolute path.")
    val = raw.strip()
    if len(val) > 1024 or not unified_rollup._is_strict_abs_path(val):
        raise ValueError("cli_bin must be a valid absolute executable path.")
    try:
        resolved = os.path.realpath(val)
        if unified_rollup._has_unsafe_path_chars(resolved):
            raise ValueError(f"cli_bin resolves to an unsafe path: {val}")
        st = os.stat(resolved)
    except OSError as exc:
        raise ValueError(f"cli_bin is not accessible: {val}") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        raise ValueError(f"cli_bin must be a regular executable file: {val}")
    if hasattr(os, "getuid"):
        if not unified_rollup.is_trusted_binary_owner(resolved, st):
            raise ValueError(f"cli_bin has untrusted owner: {val}")
        if not unified_rollup.is_safe_posix_mode(st, allow_mac_admin=True):
            raise ValueError(f"cli_bin must not be group/world-writable: {val}")
    return val


def _validate_cli_settings_path_value(
    raw: Any,
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("cli_settings_path must be a non-empty absolute .json path.")
    val = raw.strip()
    if len(val) > 1024 or not unified_rollup._is_strict_abs_path(val):
        raise ValueError("cli_settings_path must be a valid absolute path.")
    p = Path(os.path.abspath(val))
    if p.suffix.lower() != ".json":
        raise ValueError("cli_settings_path must end in .json.")
    if _has_symlink_component(p, allow_user_ancestor_symlinks=False):
        raise ValueError("cli_settings_path must not contain symlinks or reparse points.")
    p_norm = os.path.normcase(os.path.realpath(str(p)))
    forbidden_roots: List[Path] = [
        get_state_dir(env=env),
        get_default_state_dir(env=env),
        get_plugin_root(plugin_root=plugin_root, env=env),
    ]
    pd = get_plugin_data_dir(env=env)
    if pd is not None:
        forbidden_roots.append(pd)
    for root in forbidden_roots:
        r_norm = os.path.normcase(os.path.realpath(str(root)))
        if p_norm == r_norm or p_norm.startswith(r_norm.rstrip(os.sep) + os.sep):
            raise ValueError(f"cli_settings_path must be outside plugin/state directory {root}")
    return str(p)


def _validate_model_catalog_value(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("model_catalog must be a non-empty absolute file path.")
    val = raw.strip()
    if len(val) > 1024 or not unified_rollup._is_strict_abs_path(val):
        raise ValueError("model_catalog must be a valid absolute path.")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        if os.name == "nt":
            lst = os.lstat(val)
            if _is_reparse_or_symlink(lst):
                raise ValueError("model_catalog must not be a symlink or reparse point.")
        fd = os.open(val, flags)
    except OSError as exc:
        raise ValueError(f"model_catalog could not be opened safely: {val}") from exc
    try:
        st = os.fstat(fd)
        if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
            raise ValueError("model_catalog must be a regular file.")
        if st.st_size > MAX_CATALOG_BYTES:
            raise ValueError(f"model_catalog exceeds {MAX_CATALOG_BYTES // (1024 * 1024)} MiB limit.")
        if hasattr(os, "getuid"):
            if st.st_uid not in unified_rollup._trusted_system_uids():
                raise ValueError("model_catalog has untrusted owner.")
            if not unified_rollup.is_safe_posix_mode(st):
                raise ValueError("model_catalog must not be group/world-writable.")
    finally:
        os.close(fd)
    return os.path.abspath(val)


def _validate_host_config_partial(
    data: Any,
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Validate host.json per key so one stale path does not drop valid sibling overrides."""
    if not isinstance(data, Mapping):
        return {}, ["host.json must contain a JSON object."]
    warnings: List[str] = []
    unknown = sorted(set(data.keys()) - HOST_CONFIG_KEYS)
    if unknown:
        warnings.append(f"Ignored unknown host.json key(s): {', '.join(unknown)}.")
    validated: Dict[str, Any] = {}
    for key in ("disable_quota", "disable_self_update", "cli_bin", "cli_settings_path", "model_catalog"):
        if key not in data:
            continue
        try:
            if key in ("disable_quota", "disable_self_update"):
                if not isinstance(data[key], bool):
                    raise ValueError(f"host.json {key} must be a boolean.")
                validated[key] = data[key]
            elif key == "cli_bin":
                validated[key] = _validate_cli_bin_value(data[key])
            elif key == "cli_settings_path":
                validated[key] = _validate_cli_settings_path_value(
                    data[key], env=env, plugin_root=plugin_root
                )
            elif key == "model_catalog":
                validated[key] = _validate_model_catalog_value(data[key])
        except ValueError as exc:
            warnings.append(f"Ignored host.json {key} ({exc}).")
    return validated, warnings


def validate_host_config_fields(
    data: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Strictly validate a host.json object; raises ValueError on unknown keys or bad values."""
    if not isinstance(data, Mapping):
        raise ValueError("host.json must contain a JSON object.")
    unknown = sorted(set(data.keys()) - HOST_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"Unknown host.json key(s): {', '.join(unknown)}")
    validated: Dict[str, Any] = {}
    if "disable_quota" in data:
        if not isinstance(data["disable_quota"], bool):
            raise ValueError("host.json disable_quota must be a boolean.")
        validated["disable_quota"] = data["disable_quota"]
    if "disable_self_update" in data:
        if not isinstance(data["disable_self_update"], bool):
            raise ValueError("host.json disable_self_update must be a boolean.")
        validated["disable_self_update"] = data["disable_self_update"]
    if "cli_bin" in data:
        validated["cli_bin"] = _validate_cli_bin_value(data["cli_bin"])
    if "cli_settings_path" in data:
        validated["cli_settings_path"] = _validate_cli_settings_path_value(
            data["cli_settings_path"], env=env, plugin_root=plugin_root
        )
    if "model_catalog" in data:
        validated["model_catalog"] = _validate_model_catalog_value(data["model_catalog"])
    return validated


def _read_raw_host_json_for_write(host_path: Path) -> Dict[str, Any]:
    """Safely read existing host.json before CLI write, allowing 0644 repair and stale-key clearing."""
    if not os.path.lexists(str(host_path)):
        return {}
    try:
        lst = os.lstat(str(host_path))
    except OSError as exc:
        raise ValueError(f"Could not inspect host.json at {host_path}: {exc}") from exc
    if _is_reparse_or_symlink(lst) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
        raise ValueError(f"Refusing to overwrite unsafe host.json at {host_path}")
    if hasattr(os, "getuid") and lst.st_uid != os.getuid():
        raise ValueError(f"Refusing to overwrite host.json owned by another user at {host_path}")
    if lst.st_size > MAX_HOST_CONFIG_BYTES:
        raise ValueError(f"Refusing to overwrite oversized host.json at {host_path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(host_path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_HOST_CONFIG_BYTES:
            raise ValueError(f"Refusing to overwrite unsafe host.json at {host_path}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ValueError(f"Refusing to overwrite host.json owned by another user at {host_path}")
        raw_bytes = b""
        while len(raw_bytes) <= MAX_HOST_CONFIG_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            raw_bytes += chunk
        if len(raw_bytes) > MAX_HOST_CONFIG_BYTES:
            raise ValueError(f"Refusing to overwrite oversized host.json at {host_path}")
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Refusing to overwrite malformed host.json at {host_path}: {exc}") from exc
    finally:
        os.close(fd)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"Refusing to overwrite malformed host.json at {host_path}: expected JSON object")
    return dict(parsed)


def load_host_config(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load and verify per-profile host.json with fail-closed file checks and per-key validation."""
    environ = env if env is not None else os.environ
    state_dir = get_state_dir(env=environ)
    host_path = state_dir / "host.json"
    result: Dict[str, Any] = {
        "path": str(host_path),
        "exists": False,
        "overrides": {},
        "warning": None,
    }

    result["warning"] = get_profile_isolation_warning(env=environ)
    if result["warning"] is not None:
        return result
    state_str = str(state_dir)
    if not state_str or "${" in state_str or not unified_rollup._is_strict_abs_path(state_str):
        result["warning"] = "Refused to read host.json from invalid state directory."
        return result

    if not os.path.lexists(str(host_path)):
        return result
    result["exists"] = True

    dir_fd: Optional[int] = None
    fd: Optional[int] = None
    try:
        if hasattr(os, "getuid"):
            dir_fd = os.open(
                state_str,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            dst = os.fstat(dir_fd)
            if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != os.getuid() or not unified_rollup.is_safe_posix_mode(dst):
                result["warning"] = f"Ignored host.json: state directory {state_dir} has unsafe owner or permissions."
                return result
            fd = os.open(
                "host.json",
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
                dir_fd=dir_fd,
            )
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                result["warning"] = f"Ignored host.json: {host_path} must be a regular file with one link."
                return result
            if st.st_uid != os.getuid():
                result["warning"] = f"Ignored host.json: {host_path} is not owned by the current user."
                return result
            if (st.st_mode & 0o077) != 0:
                result["warning"] = (
                    f"Ignored host.json: permissions on {host_path} are too open. "
                    f"Run `chmod 600 {shlex.quote(str(host_path))}` or reconfigure with token_usage_admin.py."
                )
                return result
        else:
            dst = os.lstat(state_str)
            if _is_reparse_or_symlink(dst) or not stat.S_ISDIR(dst.st_mode):
                result["warning"] = f"Ignored host.json: state directory {state_dir} is unsafe."
                return result
            lst = os.lstat(str(host_path))
            if _is_reparse_or_symlink(lst) or not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
                result["warning"] = f"Ignored host.json: {host_path} is a symlink/reparse point or hard link."
                return result
            fd = os.open(str(host_path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
            st = os.fstat(fd)

        if st.st_size > MAX_HOST_CONFIG_BYTES:
            result["warning"] = f"Ignored host.json: file exceeds {MAX_HOST_CONFIG_BYTES} byte limit."
            return result

        raw_bytes = b""
        while len(raw_bytes) <= MAX_HOST_CONFIG_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            raw_bytes += chunk
        if len(raw_bytes) > MAX_HOST_CONFIG_BYTES:
            result["warning"] = f"Ignored host.json: file exceeds {MAX_HOST_CONFIG_BYTES} byte limit."
            return result

        parsed = json.loads(raw_bytes.decode("utf-8"))
        validated, warnings = _validate_host_config_partial(parsed, env=environ, plugin_root=plugin_root)
        result["overrides"] = validated
        if warnings:
            result["warning"] = " ".join(warnings)
        return result
    except FileNotFoundError:
        result["exists"] = False
        return result
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        result["warning"] = f"Ignored host.json ({exc})."
        return result
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass


def save_host_config(
    updates: Mapping[str, Any],
    *,
    clear_keys: Tuple[str, ...] = (),
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Atomically write validated host.json at 0600 inside 0700 state dir (CLI/wizard only)."""
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Configuration writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)
    unknown = sorted((set(updates.keys()) | set(clear_keys)) - HOST_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"Unknown host.json key(s): {', '.join(unknown)}")

    host_path = get_host_config_path(env=environ)
    with _settings_lock(env=environ, lock_dir=host_path.parent):
        raw_existing = _read_raw_host_json_for_write(host_path)
        # Validate explicit updates strictly; drop any unknown keys from old file on write.
        validated_updates = validate_host_config_fields(updates, env=environ, plugin_root=plugin_root)
        merged: Dict[str, Any] = {k: v for k, v in raw_existing.items() if k in HOST_CONFIG_KEYS}
        for k in clear_keys:
            merged.pop(k, None)
        merged.update(validated_updates)
        # Validate preserved siblings; keep valid siblings so a moved binary does not block unrelated saves.
        validated_all, _ = _validate_host_config_partial(merged, env=environ, plugin_root=plugin_root)
        # Ensure all newly requested updates survived validation.
        for k, v in validated_updates.items():
            validated_all[k] = v
        if not validated_all:
            if os.path.lexists(str(host_path)):
                lst = os.lstat(str(host_path))
                if not _is_reparse_or_symlink(lst) and stat.S_ISREG(lst.st_mode):
                    os.unlink(str(host_path))
        else:
            _atomic_write_json(host_path, validated_all, file_mode=0o600, restrict_parent_dir=True)
    return load_host_config(env=environ, plugin_root=plugin_root)


def get_host_model_catalog_path(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Optional[str]:
    """Return validated host.json model_catalog path if active, else None."""
    hc = load_host_config(env=env, plugin_root=plugin_root)
    val = hc["overrides"].get("model_catalog")
    return str(val) if isinstance(val, str) and val else None


def is_quota_disabled(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> bool:
    """Return True if quota is disabled via TOKEN_USAGE_DISABLE_QUOTA or host.json."""
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return True
    raw = environ.get("TOKEN_USAGE_DISABLE_QUOTA")
    if isinstance(raw, str) and raw.strip():
        try:
            return parse_bool_value(raw)
        except ValueError:
            pass
    hc = load_host_config(env=environ, plugin_root=plugin_root)
    return bool(hc["overrides"].get("disable_quota", False))


def host_config_env(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, str]:
    """Return an env dict with host.json defaults applied below explicit env vars.

    Note: host.json model_catalog is intentionally NOT injected into
    TOKEN_USAGE_MODEL_CATALOG so it remains export-eligible for unified rollups.
    """
    environ = dict(env if env is not None else os.environ)
    if get_profile_isolation_warning(env=environ) is not None:
        # host.json, which may forbid these, can't be found: don't assume it allows them.
        environ["TOKEN_USAGE_DISABLE_SELF_UPDATE"] = "1"
        environ["_TOKEN_USAGE_INVALID_PROFILE"] = "1"
        environ["TOKEN_USAGE_UPDATE_STATE_DIR"] = str(_INVALID_PROFILE_DIR)
        environ["TOKEN_USAGE_DISABLE_QUOTA"] = "1"
        return environ
    hc = load_host_config(env=environ, plugin_root=plugin_root)["overrides"]

    if environ.get("TOKEN_USAGE_UPDATE_STATE_DIR", "").strip():
        environ["_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT"] = "1"
    else:
        environ.pop("_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT", None)
        environ["TOKEN_USAGE_UPDATE_STATE_DIR"] = str(get_state_dir(env=environ) / "update")

    if hc.get("disable_quota") and not environ.get("TOKEN_USAGE_DISABLE_QUOTA", "").strip():
        environ["TOKEN_USAGE_DISABLE_QUOTA"] = "1"
    if hc.get("disable_self_update") and not (environ.get("TOKEN_USAGE_DISABLE_SELF_UPDATE") or "").strip():
        environ["TOKEN_USAGE_DISABLE_SELF_UPDATE"] = "1"
        environ["_TOKEN_USAGE_HOST_DISABLE_SELF_UPDATE"] = "1"
    if hc.get("cli_bin"):
        # Explicit env > host.json (respect both AGY_BIN and ANTIGRAVITY_AGENTAPI_EXE).
        if not (
            environ.get("AGY_BIN", "").strip()
            or environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
        ):
            environ["AGY_BIN"] = str(hc["cli_bin"])
    if hc.get("cli_settings_path") and not environ.get("TOKEN_USAGE_AGY_SETTINGS_FILE", "").strip():
        environ["TOKEN_USAGE_AGY_SETTINGS_FILE"] = str(hc["cli_settings_path"])
    return environ


# ---------------------------------------------------------------------------
# Prompt excerpt policy validation
# ---------------------------------------------------------------------------


def validate_prompt_excerpt_policy(value: Any) -> Dict[str, Any]:
    """Validate and normalize a prompt_excerpt_policy object."""
    if not isinstance(value, Mapping):
        raise ValueError("prompt_excerpt_policy must be a JSON object.")
    unknown = sorted(set(value.keys()) - _EXCERPT_POLICY_KEYS)
    if unknown:
        raise ValueError(f"Unknown prompt_excerpt_policy field(s): {', '.join(unknown)}")
    enabled = parse_bool_value(value.get("enabled", False))
    if not enabled:
        return dict(DEFAULT_PROMPT_EXCERPT_POLICY)

    scope = value.get("scope")
    if not isinstance(scope, str) or scope not in ("conversation", "all_local"):
        raise ValueError("prompt_excerpt_policy.scope must be 'conversation' or 'all_local' when enabled.")

    visibility = value.get("visibility")
    if not isinstance(visibility, str) or visibility not in ("model", "app_only"):
        raise ValueError("prompt_excerpt_policy.visibility must be 'model' or 'app_only' when enabled.")

    cid = value.get("conversation_id")
    if scope == "conversation":
        if not isinstance(cid, str) or not cid.strip() or not _CID_RE.fullmatch(cid.strip()):
            raise ValueError("prompt_excerpt_policy.conversation_id must be a valid conversation ID for conversation scope.")
        cid = cid.strip()
    else:
        cid = None

    root = value.get("transcript_root")
    if root is not None:
        if not isinstance(root, str) or not root.strip() or len(root) > 1024 or _CONTROL_CHARS_RE.search(root):
            raise ValueError("prompt_excerpt_policy.transcript_root must be a valid path string or null.")
        root = os.path.realpath(os.path.expanduser(root.strip()))

    allow_export = parse_bool_value(value.get("allow_export", False))
    return {
        "enabled": True,
        "scope": scope,
        "conversation_id": cid,
        "transcript_root": root,
        "visibility": visibility,
        "allow_export": allow_export,
    }


def _coerce_stored_excerpt_policy(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        return dict(DEFAULT_PROMPT_EXCERPT_POLICY)
    try:
        return validate_prompt_excerpt_policy(raw)
    except ValueError:
        return dict(DEFAULT_PROMPT_EXCERPT_POLICY)


def is_detailed_breakdown_authorized(
    policy: Mapping[str, Any],
    *,
    conversation_id: Optional[str],
    transcript_root: Optional[str] = None,
    require_model_visible: bool = True,
    require_export: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Verify persisted prompt_excerpt_policy for a specific request."""
    norm = _coerce_stored_excerpt_policy(policy)
    if not norm["enabled"]:
        return False, "Prompt excerpts are disabled. Opt in via update_token_usage_security or Preferences first."
    if require_model_visible and norm["visibility"] != "model":
        return False, "Prompt excerpts are not authorized for model-visible results."
    if require_export and not norm["allow_export"]:
        return False, "Exporting prompt excerpts is disabled (allow_export is false)."
    if norm["scope"] == "conversation":
        if not conversation_id or conversation_id != norm["conversation_id"]:
            return False, (
                f"Prompt excerpts are authorized only for conversation {norm['conversation_id']!r}, "
                f"not {conversation_id!r}."
            )
    elif norm["scope"] != "all_local":
        return False, "Prompt excerpt scope is not authorized."
    if norm["transcript_root"] is not None:
        if not transcript_root:
            return False, "Cannot verify transcript root against authorized prompt_excerpt_policy."
        req_root = os.path.realpath(os.path.expanduser(str(transcript_root)))
        if req_root != norm["transcript_root"]:
            return False, "Requested transcript root does not match the authorized prompt_excerpt_policy root."
    return True, None


# ---------------------------------------------------------------------------
# agy settings.json & hooks.json sync
# ---------------------------------------------------------------------------


def _get_agy_settings_path_info(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Tuple[Path, bool]:
    """Return (settings_path, from_host_config) for agy CLI settings.json."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_AGY_SETTINGS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser(), False
    hc = load_host_config(env=environ, plugin_root=plugin_root)["overrides"]
    if hc.get("cli_settings_path"):
        return Path(str(hc["cli_settings_path"])), True
    if not is_default_agy_profile(env=environ):
        return _INVALID_PROFILE_DIR / "settings.json", False
    home = _resolve_home_dir(env=environ)
    return home / ".gemini" / "antigravity-cli" / "settings.json", False


def get_statusline_unavailable_reason(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Optional[str]:
    """Return why this profile's status line can't be changed, or None if it can.

    An isolated profile must name its CLI settings file: the default one
    belongs to the default profile, and we don't know where agy keeps others.
    """
    path = get_agy_settings_path(env=env, plugin_root=plugin_root)
    if _INVALID_PROFILE_DIR not in path.parents:
        return None
    return (
        "The agy settings.json for this isolated profile is not known, and the default profile's "
        "was left alone. To name it, run: token_usage_admin.py set-host --cli-settings-path <path>"
    )


def get_shared_hooks_reason(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Optional[str]:
    """Return why an isolated profile must not change hooks.json, or None if it may.

    hooks.json is part of the installed plugin, so other profiles use it too
    unless the plugin is installed inside this profile's own directory.
    """
    if is_default_agy_profile(env=env):
        return None
    iso_root = get_isolated_profile_root(env=env)
    if iso_root is not None:
        iso_real = os.path.normcase(os.path.realpath(str(iso_root)))
        root_real = os.path.normcase(os.path.realpath(str(get_plugin_root(plugin_root=plugin_root, env=env))))
        if root_real.startswith(iso_real.rstrip(os.sep) + os.sep):
            return None
    return (
        "hooks.json is shared with other Antigravity profiles, so it was left alone. "
        "Change precision_speed_hooks from the default profile."
    )


def get_agy_settings_path(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Path:
    """Resolve the agy CLI settings.json path (explicit env > host.json > default)."""
    path, _from_hc = _get_agy_settings_path_info(env=env, plugin_root=plugin_root)
    return path


def get_statusline_script_path(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the absolute path to scripts/statusline.py for this plugin."""
    return get_plugin_root(plugin_root=plugin_root, env=env) / "scripts" / "statusline.py"


def build_statusline_command(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Build the portable statusLine command invoking this plugin's statusline.py."""
    script_path = str(get_statusline_script_path(plugin_root=plugin_root, env=env))
    if os.name == "nt":
        return f'python "{script_path}"'
    return f"python3 {shlex.quote(script_path)}"


def _quote_cmd_arg(val: str) -> str:
    if os.name == "nt":
        escaped = val.replace('"', '\\"')
        return f'"{escaped}"'
    return shlex.quote(val)


def build_admin_commands(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, str]:
    """Build portable copy-pasteable shell commands targeting scripts/token_usage_admin.py for the active profile."""
    environ = env if env is not None else os.environ
    admin_script = str(get_plugin_root(plugin_root=plugin_root, env=environ) / "scripts" / "token_usage_admin.py")
    iso_root = get_isolated_profile_root(env=environ)
    plugin_data = get_plugin_data_dir(env=environ)
    status, _derived = derive_plugin_data_app_root_status(env=environ)
    py = "python" if os.name == "nt" else "python3"
    base = f"{py} {_quote_cmd_arg(admin_script)}"
    if iso_root is not None:
        base += f" --app-data-dir {_quote_cmd_arg(str(iso_root))}"
    if plugin_data is not None and status == "not_profile_shaped":
        expected = (iso_root / "plugin_data" / "token-usage") if iso_root is not None else get_default_state_dir(env=environ)
        if os.path.normcase(os.path.realpath(str(plugin_data))) != os.path.normcase(os.path.realpath(str(expected))):
            base += f" --plugin-data {_quote_cmd_arg(str(plugin_data))}"
    return {
        "script_path": admin_script,
        "base": base,
        "wizard": base,
        "enable_unified": f"{base} enable-unified",
        "disable_unified": f"{base} disable-unified",
        "prepare_uninstall": f"{base} prepare-uninstall",
        "install_cli": f"{base} install-cli",
        "list_rollups": f"{base} list-rollups",
        "export_rollup": f"{base} export-rollup",
        "print_rollup_env": f"{base} print-rollup-env",
    }


def _is_our_statusline_command(
    command: Any,
    script_path: Path,
) -> bool:
    """Return True if a statusLine command string invokes this plugin's statusline.py."""
    if not isinstance(command, str) or not command.strip():
        return False
    norm_cmd = os.path.normcase(command.strip())
    norm_script = os.path.normcase(str(script_path))
    if norm_script in norm_cmd:
        return True
    norm_slashes = norm_cmd.replace("\\", "/")
    return "token-usage/scripts/statusline.py" in norm_slashes


def _read_statusline_state(
    settings_path: Path,
    script_path: Path,
    *,
    strict_ancestors: bool = False,
) -> Dict[str, Any]:
    """Inspect settings.json for our statusLine state."""
    state: Dict[str, Any] = {
        "enabled_on_disk": None,
        "command_on_disk": None,
        "managed_by_plugin": False,
        "settings_exists": False,
    }
    try:
        if (
            _has_symlink_component(settings_path, allow_user_ancestor_symlinks=not strict_ancestors)
            or not settings_path.is_file()
        ):
            return state
        st = settings_path.stat()
        if st.st_size > MAX_SETTINGS_BYTES:
            return state
        state["settings_exists"] = True
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return state
    if not isinstance(raw, Mapping):
        return state
    sl = raw.get("statusLine")
    if not isinstance(sl, Mapping):
        state["enabled_on_disk"] = False
        return state
    cmd = sl.get("command")
    state["command_on_disk"] = cmd if isinstance(cmd, str) else None
    is_ours = _is_our_statusline_command(cmd, script_path)
    state["managed_by_plugin"] = is_ours
    if is_ours:
        state["enabled_on_disk"] = bool(sl.get("enabled", True))
    else:
        state["enabled_on_disk"] = False
    return state


def _is_path_writable(target_path: Path) -> bool:
    try:
        if target_path.exists():
            return os.access(target_path, os.W_OK) and os.access(target_path.parent, os.W_OK)
        parent = target_path.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        return parent.is_dir() and os.access(parent, os.W_OK)
    except OSError:
        return False


def sync_agy_statusline(
    enabled: bool,
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    previous_statusline: Any = None,
) -> Dict[str, Any]:
    """Enable or disable this plugin's statusLine entry in agy CLI settings.json."""
    environ = env if env is not None else os.environ
    unavailable = get_statusline_unavailable_reason(env=environ, plugin_root=plugin_root)
    settings_path, strict_ancestors = _get_agy_settings_path_info(env=environ, plugin_root=plugin_root)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    command = build_statusline_command(plugin_root=plugin_root, env=environ)
    target = bool(enabled)

    result: Dict[str, Any] = {
        "synced": False,
        "settings_path": str(settings_path) if unavailable is None else None,
        "script_path": str(script_path),
        "command": command,
        "enabled": target,
        "skipped": unavailable is not None,
        "restored_previous": False,
        "saved_previous": None,
        "clear_previous": False,
        "error": unavailable,
    }
    if unavailable is not None:
        return result

    try:
        if _has_symlink_component(settings_path, allow_user_ancestor_symlinks=not strict_ancestors):
            result["error"] = f"Refusing to modify symlinked settings.json path at {settings_path}"
            return result
        if target and not script_path.is_file():
            result["error"] = f"statusline.py not found at {script_path}"
            return result

        existing_mode: Optional[int] = 0o600
        if settings_path.exists():
            if not settings_path.is_file():
                result["error"] = f"settings.json is not a regular file: {settings_path}"
                return result
            st = settings_path.stat()
            if st.st_size > MAX_SETTINGS_BYTES:
                result["error"] = f"settings.json exceeds {MAX_SETTINGS_BYTES // (1024 * 1024)} MiB limit"
                return result
            existing_mode = st.st_mode & 0o777
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                result["error"] = "settings.json must contain a JSON object"
                return result
        else:
            if not target:
                result["synced"] = True
                return result
            raw = {}

        current_sl = raw.get("statusLine")
        current_is_ours = isinstance(current_sl, Mapping) and _is_our_statusline_command(
            current_sl.get("command"), script_path
        )

        if target:
            new_sl: Dict[str, Any] = dict(current_sl) if current_is_ours else {}
            if isinstance(current_sl, Mapping) and not current_is_ours:
                result["saved_previous"] = dict(current_sl)
            new_sl["type"] = "command"
            new_sl["command"] = command
            new_sl["enabled"] = True
            if raw.get("statusLine") == new_sl and settings_path.exists():
                result["synced"] = True
                return result
            raw["statusLine"] = new_sl
            _atomic_write_json(
                settings_path,
                raw,
                file_mode=existing_mode,
                restrict_parent_dir=False,
            )
            result["synced"] = True
            return result

        if not current_is_ours:
            result["synced"] = True
            return result

        if isinstance(previous_statusline, Mapping) and previous_statusline:
            raw["statusLine"] = dict(previous_statusline)
            result["restored_previous"] = True
            result["clear_previous"] = True
        else:
            raw.pop("statusLine", None)
            result["clear_previous"] = True

        _atomic_write_json(
            settings_path,
            raw,
            file_mode=existing_mode,
            restrict_parent_dir=False,
        )
        result["synced"] = True
        return result
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
        return result


def _atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    file_mode: Optional[int] = 0o600,
    restrict_parent_dir: bool = False,
) -> None:
    if os.path.lexists(str(path)):
        try:
            if _is_reparse_or_symlink(os.lstat(str(path))):
                raise OSError(f"Refusing to write through symlink: {path}")
        except FileNotFoundError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    if restrict_parent_dir:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    text = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        if file_mode is not None:
            try:
                os.fchmod(fd, file_mode)
            except (AttributeError, OSError):
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.path.lexists(str(path)) and _is_reparse_or_symlink(os.lstat(str(path))):
            raise OSError(f"Refusing to replace symlink: {path}")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_hooks_enabled(hooks_path: Path) -> Optional[bool]:
    try:
        if not hooks_path.is_file():
            return None
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    entry = data.get(HOOK_NAME)
    if not isinstance(entry, Mapping):
        return None
    enabled = entry.get("enabled", True)
    return bool(enabled) if isinstance(enabled, bool) else None


def _is_hooks_writable(hooks_path: Path) -> bool:
    if hooks_path.exists():
        return os.access(hooks_path, os.W_OK) and os.access(hooks_path.parent, os.W_OK)
    return hooks_path.parent.is_dir() and os.access(hooks_path.parent, os.W_OK)


def sync_hooks_json(
    enabled: bool,
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Update the 'enabled' flag for token-usage-speed in <PLUGIN_ROOT>/hooks.json."""
    root = get_plugin_root(plugin_root=plugin_root, env=env)
    hooks_path = root / "hooks.json"
    target = bool(enabled)
    result: Dict[str, Any] = {
        "synced": False,
        "hooks_path": str(hooks_path),
        "enabled": target,
        "skipped": False,
        "error": None,
    }
    shared = get_shared_hooks_reason(env=env, plugin_root=plugin_root)
    if shared is not None:
        result["skipped"] = True
        result["error"] = shared
        return result
    try:
        if os.path.lexists(str(hooks_path)) and _is_reparse_or_symlink(os.lstat(str(hooks_path))):
            result["error"] = f"Refusing to modify symlinked hooks.json at {hooks_path}"
            return result
        if not hooks_path.is_file():
            result["error"] = f"hooks.json not found at {hooks_path}"
            return result
        raw = json.loads(hooks_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            result["error"] = "hooks.json must contain a JSON object"
            return result
        entry = raw.get(HOOK_NAME)
        if not isinstance(entry, dict):
            result["error"] = f"Hook entry '{HOOK_NAME}' not found in hooks.json"
            return result
        if entry.get("enabled") is target:
            result["synced"] = True
            return result
        entry["enabled"] = target
        existing_mode = hooks_path.stat().st_mode & 0o777
        _atomic_write_json(hooks_path, raw, file_mode=existing_mode, restrict_parent_dir=False)
        result["synced"] = True
        return result
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
        return result


def _read_env_overrides(env: Optional[Mapping[str, str]] = None) -> Dict[str, bool]:
    environ = env if env is not None else os.environ
    overrides: Dict[str, bool] = {}

    hide_raw = environ.get("TOKEN_USAGE_HIDE_SIDEBAR")
    if isinstance(hide_raw, str) and hide_raw.strip():
        try:
            overrides["show_sidebar_entrypoint"] = not parse_bool_value(hide_raw)
        except ValueError:
            pass

    show_raw = environ.get("TOKEN_USAGE_SHOW_SIDEBAR")
    if isinstance(show_raw, str) and show_raw.strip():
        try:
            overrides["show_sidebar_entrypoint"] = parse_bool_value(show_raw)
        except ValueError:
            pass

    hooks_raw = environ.get("TOKEN_USAGE_PRECISION_HOOKS")
    if isinstance(hooks_raw, str) and hooks_raw.strip():
        try:
            overrides["precision_speed_hooks"] = parse_bool_value(hooks_raw)
        except ValueError:
            pass

    return overrides


@contextmanager
def _settings_lock(
    env: Optional[Mapping[str, str]] = None,
    *,
    lock_dir: Optional[Path] = None,
    timeout: float = 10.0,
) -> Iterator[None]:
    """Serialize preference and settings read-modify-write cycles portably (POSIX & Windows)."""
    target_dir = lock_dir if lock_dir is not None else get_preferences_path(env=env).parent
    existed = target_dir.exists()
    target_dir.mkdir(parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass
    lock_path = target_dir / LOCK_FILENAME
    if os.path.lexists(str(lock_path)):
        lst = os.lstat(str(lock_path))
        if _is_reparse_or_symlink(lst) or not stat.S_ISREG(lst.st_mode):
            raise PermissionError(f"Unsafe settings lock file: {lock_path}")
    fd = unified_rollup.open_lock_file(lock_path)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Unsafe settings lock file: {lock_path}")
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        deadline = time.monotonic() + max(0.5, timeout)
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
                    raise TimeoutError(f"Timed out waiting for settings lock {lock_path}") from None
                time.sleep(delay + (secrets.randbelow(20) / 1000.0))
                delay = min(delay * 1.5, 0.15)
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"\0")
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


def _is_own_state_dir(parent_dir: Path, env: Mapping[str, str]) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(parent_dir))) == os.path.normcase(
            os.path.realpath(str(get_state_dir(env=env)))
        )
    except OSError:
        return False


def _read_stored_checked(prefs_path: Path) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
    """Fail-closed reader for preferences.json.

    Returns (data_or_None, file_exists, warning_or_None).
    On symlink, reparse point, oversized (>256 KiB), unreadable, or invalid JSON,
    returns (None, True, warning) so callers fail closed and refuse to overwrite.
    """
    try:
        st = os.lstat(str(prefs_path))
    except FileNotFoundError:
        return {}, False, None
    except OSError as exc:
        return None, True, f"Could not inspect preferences.json: {exc}"

    if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
        return None, True, f"preferences.json at {prefs_path} is a symlink or non-regular file."
    if st.st_nlink != 1:
        return None, True, f"preferences.json at {prefs_path} must not have multiple hard links."
    if st.st_size > MAX_PREFS_BYTES:
        return None, True, f"preferences.json at {prefs_path} exceeds {MAX_PREFS_BYTES} byte limit."

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(prefs_path), flags)
    except OSError as exc:
        return None, True, f"Could not open preferences.json: {exc}"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1 or fst.st_size > MAX_PREFS_BYTES:
            return None, True, f"preferences.json at {prefs_path} failed post-open file verification."
        raw_bytes = b""
        while len(raw_bytes) <= MAX_PREFS_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            raw_bytes += chunk
        if len(raw_bytes) > MAX_PREFS_BYTES:
            return None, True, f"preferences.json at {prefs_path} exceeds {MAX_PREFS_BYTES} byte limit."
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, True, f"preferences.json at {prefs_path} is malformed or unreadable ({exc})."
    finally:
        os.close(fd)

    if not isinstance(parsed, Mapping):
        return None, True, f"preferences.json at {prefs_path} must contain a JSON object."
    return dict(parsed), True, None


def _maybe_migrate_default_agy_prefs(
    env: Mapping[str, str],
    plugin_root: Optional[Path] = None,
) -> None:
    """One-time fail-closed migration from 1.5.0 per-surface preferences into ~/.gemini/config/token-usage/."""
    if (env.get("TOKEN_USAGE_PREFS_FILE") or "").strip():
        return
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=env):
        return
    if not is_default_agy_profile(env=env):
        return
    # Skip if a test isolated PLUGIN_DATA outside built-in default surfaces.
    status, _derived = derive_plugin_data_app_root_status(env=env)
    if get_plugin_data_dir(env=env) is not None and status == "not_profile_shaped":
        return

    target = get_preferences_path(env=env)
    if os.path.lexists(str(target)):
        return

    home = _resolve_home_dir(env=env)
    legacy_paths = [
        home / ".gemini" / sub / "plugin_data" / "token-usage" / "preferences.json"
        for sub in DEFAULT_APP_DATA_SUBDIRS
    ] + [home / ".gemini" / "config" / "token-usage-prefs.json"]

    valid_sources: List[Tuple[int, Dict[str, Any]]] = []
    any_corrupt_legacy = False
    for lp in legacy_paths:
        if os.path.lexists(str(lp)) and _has_symlink_component(lp, allow_user_ancestor_symlinks=False):
            any_corrupt_legacy = True
            continue
        data, exists, warning = _read_stored_checked(lp)
        if exists:
            if warning is not None or data is None:
                any_corrupt_legacy = True
                continue
            try:
                mtime_ns = os.lstat(str(lp)).st_mtime_ns
            except OSError:
                mtime_ns = 0
            valid_sources.append((mtime_ns, data))

    if not valid_sources:
        return

    valid_sources.sort(key=lambda item: item[0], reverse=True)
    newest = valid_sources[0][1]

    migrated: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if key in newest and isinstance(newest[key], bool):
            migrated[key] = newest[key]
    # Scan all valid legacy sources newest-first so CLI's _previous_statusline isn't lost if Desktop wrote later.
    for _, src_data in valid_sources:
        prev = src_data.get(PREVIOUS_STATUSLINE_META_KEY)
        if isinstance(prev, Mapping):
            migrated[PREVIOUS_STATUSLINE_META_KEY] = dict(prev)
            break

    # Reconcile agy_statusline with on-disk settings.json whenever settings.json is readable.
    settings_path, strict_anc = _get_agy_settings_path_info(env=env, plugin_root=plugin_root)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=env)
    sl_state = _read_statusline_state(settings_path, script_path, strict_ancestors=strict_anc)
    if sl_state["enabled_on_disk"] is not None:
        migrated["agy_statusline"] = bool(sl_state["enabled_on_disk"])
    # Preserve saved precision_speed_hooks across upgrades (installer resets hooks.json to false
    # before sync_preferences_on_startup runs); fall back to hooks.json only when no legacy file set it.
    if not any("precision_speed_hooks" in d and isinstance(d["precision_speed_hooks"], bool) for _, d in valid_sources):
        hooks_enabled = _read_hooks_enabled(get_plugin_root(plugin_root=plugin_root, env=env) / "hooks.json")
        if hooks_enabled is not None:
            migrated["precision_speed_hooks"] = bool(hooks_enabled)

    # Fail-closed merge for prompt_excerpt_policy: keep enabled ONLY if zero legacy files were
    # corrupt/symlinked AND every legacy file agrees.
    policies = [_coerce_stored_excerpt_policy(d.get("prompt_excerpt_policy")) for _, d in valid_sources]
    if not any_corrupt_legacy and policies and all(p == policies[0] for p in policies) and policies[0].get("enabled"):
        migrated["prompt_excerpt_policy"] = policies[0]
    else:
        migrated["prompt_excerpt_policy"] = dict(DEFAULT_PROMPT_EXCERPT_POLICY)

    migrated["unified_rollup"] = False
    migrated["profile_label"] = ""

    try:
        with _settings_lock(env=env):
            if not os.path.lexists(str(target)):
                _atomic_write_json(
                    target,
                    migrated,
                    file_mode=0o600,
                    restrict_parent_dir=_is_own_state_dir(target.parent, env),
                )
    except OSError:
        pass


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load effective preferences merged with disk state, host.json status, and env overrides."""
    environ = env if env is not None else os.environ
    isolation_warning = get_profile_isolation_warning(env=environ)
    if isolation_warning is None:
        _maybe_migrate_default_agy_prefs(environ, plugin_root=plugin_root)

    prefs_path = get_preferences_path(env=environ)
    if isolation_warning is not None:
        stored_raw, file_exists, prefs_warning = None, False, isolation_warning
    else:
        stored_raw, file_exists, prefs_warning = _read_stored_checked(prefs_path)

    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    unified_enabled = False
    profile_label = ""
    excerpt_policy = dict(DEFAULT_PROMPT_EXCERPT_POLICY)

    if stored_raw is not None and prefs_warning is None:
        for key in ALLOWED_PREF_KEYS:
            if key in stored_raw and isinstance(stored_raw[key], bool):
                effective[key] = stored_raw[key]
        excerpt_policy = _coerce_stored_excerpt_policy(stored_raw.get("prompt_excerpt_policy"))
        if stored_raw.get("unified_rollup") is True:
            unified_enabled = True
        raw_label = stored_raw.get("profile_label")
        if isinstance(raw_label, str) and raw_label:
            try:
                profile_label = unified_rollup.validate_profile_label(raw_label)
            except ValueError:
                profile_label = ""

    unified_disabled_by_env = unified_rollup.is_unified_disabled_by_env(env=environ)
    if unified_disabled_by_env or prefs_warning is not None:
        unified_enabled = False

    overrides = _read_env_overrides(env=environ)
    effective.update(overrides)

    root = get_plugin_root(plugin_root=plugin_root, env=environ)
    hooks_path = root / "hooks.json"
    hooks_enabled = _read_hooks_enabled(hooks_path)

    settings_path, strict_anc = _get_agy_settings_path_info(env=environ, plugin_root=plugin_root)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    sl_state = _read_statusline_state(settings_path, script_path, strict_ancestors=strict_anc)

    statusline_reason = get_statusline_unavailable_reason(env=environ, plugin_root=plugin_root)
    hooks_reason = get_shared_hooks_reason(env=environ, plugin_root=plugin_root)
    host_cfg = load_host_config(env=environ, plugin_root=plugin_root)
    rollup_info = unified_rollup.resolve_rollup_dir_info(env=environ)

    return {
        "show_sidebar_entrypoint": bool(effective["show_sidebar_entrypoint"]),
        "precision_speed_hooks": bool(effective["precision_speed_hooks"]),
        "agy_statusline": bool(effective["agy_statusline"]),
        "prompt_excerpt_policy": excerpt_policy,
        "unified_rollup": bool(unified_enabled),
        "profile_label": profile_label,
        "unified_rollup_disabled_by_env": unified_disabled_by_env,
        "rollup_dir": str(rollup_info["path"]) if rollup_info["path"] is not None else None,
        "rollup_dir_warning": rollup_info.get("error"),
        "state_dir": str(get_state_dir(env=environ)),
        "is_default_profile": is_default_agy_profile(env=environ),
        "prefs_path": str(prefs_path),
        "prefs_file_exists": file_exists,
        "prefs_warning": prefs_warning,
        "host_config": host_cfg,
        # Without a valid profile, the commands would act on the default one.
        "admin_commands": {}
        if isolation_warning is not None
        else build_admin_commands(env=environ, plugin_root=plugin_root),
        "hooks_path": str(hooks_path),
        "hooks_enabled_on_disk": hooks_enabled,
        "hooks_writable": hooks_reason is None and _is_hooks_writable(hooks_path),
        "hooks_unavailable_reason": hooks_reason,
        "statusline_settings_path": str(settings_path) if statusline_reason is None else None,
        "statusline_script_path": str(script_path),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": statusline_reason is None and _is_path_writable(settings_path),
        "statusline_unavailable_reason": statusline_reason,
        "env_overrides": overrides,
        "writes_disabled": env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ),
    }


def _extract_preserved_disk(stored: Mapping[str, Any]) -> Dict[str, Any]:
    current_disk: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if key in stored and isinstance(stored[key], bool):
            current_disk[key] = stored[key]
    if "prompt_excerpt_policy" in stored:
        current_disk["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
    if isinstance(stored.get("unified_rollup"), bool):
        current_disk["unified_rollup"] = stored["unified_rollup"]
    else:
        current_disk["unified_rollup"] = False
    raw_label = stored.get("profile_label")
    if isinstance(raw_label, str) and raw_label:
        try:
            current_disk["profile_label"] = unified_rollup.validate_profile_label(raw_label)
        except ValueError:
            current_disk["profile_label"] = ""
    else:
        current_disk["profile_label"] = ""
    prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
    if isinstance(prev, Mapping):
        current_disk[PREVIOUS_STATUSLINE_META_KEY] = dict(prev)
    return current_disk


def save_preferences(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, persist, and apply benign UI/status-line preference updates."""
    if not isinstance(updates, Mapping):
        raise ValueError("Preferences update must be a mapping.")

    unknown = sorted(set(updates.keys()) - ALLOWED_PREF_KEYS)
    if unknown:
        raise ValueError(
            f"Unknown preference key(s): {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(ALLOWED_PREF_KEYS))}"
        )

    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)

    _maybe_migrate_default_agy_prefs(environ, plugin_root=plugin_root)
    parsed_updates = {key: parse_bool_value(val) for key, val in updates.items()}
    prefs_path = get_preferences_path(env=environ)

    with _settings_lock(env=environ):
        stored, _exists, warning = _read_stored_checked(prefs_path)
        if warning is not None or stored is None:
            raise ValueError(f"Refusing to overwrite preferences.json: {warning}")
        current_disk = _extract_preserved_disk(stored)
        previous_statusline = current_disk.get(PREVIOUS_STATUSLINE_META_KEY)
        current_disk.update(
            {
                key: val
                for key, val in parsed_updates.items()
                # Don't record a change that this profile isn't allowed to make.
                if not (key == "agy_statusline" and get_statusline_unavailable_reason(environ, plugin_root))
                and not (key == "precision_speed_hooks" and get_shared_hooks_reason(environ, plugin_root))
            }
        )

        statusline_sync: Optional[Dict[str, Any]] = None
        if "agy_statusline" in parsed_updates:
            statusline_sync = sync_agy_statusline(
                parsed_updates["agy_statusline"],
                plugin_root=plugin_root,
                env=environ,
                previous_statusline=previous_statusline,
            )
            if statusline_sync.get("synced"):
                if isinstance(statusline_sync.get("saved_previous"), Mapping):
                    current_disk[PREVIOUS_STATUSLINE_META_KEY] = dict(statusline_sync["saved_previous"])
                elif statusline_sync.get("clear_previous"):
                    current_disk.pop(PREVIOUS_STATUSLINE_META_KEY, None)

        _atomic_write_json(
            prefs_path,
            current_disk,
            file_mode=0o600,
            restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
        )

        hooks_sync: Optional[Dict[str, Any]] = None
        if "precision_speed_hooks" in parsed_updates:
            hooks_sync = sync_hooks_json(
                parsed_updates["precision_speed_hooks"],
                plugin_root=plugin_root,
                env=environ,
            )

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["hooks_sync"] = hooks_sync
    result["statusline_sync"] = statusline_sync
    return result


def save_security_settings(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate and persist sensitive security/policy settings (prompt_excerpt_policy, unified_rollup, profile_label)."""
    if not isinstance(updates, Mapping):
        raise ValueError("Security settings update must be a mapping.")
    unknown = sorted(set(updates.keys()) - SECURITY_SETTING_KEYS)
    if unknown:
        raise ValueError(
            f"Unknown security setting key(s): {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(SECURITY_SETTING_KEYS))}"
        )
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)

    _maybe_migrate_default_agy_prefs(environ, plugin_root=plugin_root)
    parsed: Dict[str, Any] = {}
    if "prompt_excerpt_policy" in updates:
        parsed["prompt_excerpt_policy"] = validate_prompt_excerpt_policy(updates["prompt_excerpt_policy"])
    if "unified_rollup" in updates:
        if unified_rollup.is_unified_disabled_by_env(env=environ) and parse_bool_value(updates["unified_rollup"]):
            raise PermissionError("Unified rollup is disabled by TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP.")
        parsed["unified_rollup"] = parse_bool_value(updates["unified_rollup"])
    if "profile_label" in updates:
        parsed["profile_label"] = unified_rollup.validate_profile_label(updates["profile_label"])

    prefs_path = get_preferences_path(env=environ)
    unified_rollup_sync: Optional[Dict[str, Any]] = None
    with _settings_lock(env=environ):
        stored, _exists, warning = _read_stored_checked(prefs_path)
        if warning is not None or stored is None:
            raise ValueError(f"Refusing to overwrite preferences.json: {warning}")
        current_disk = _extract_preserved_disk(stored)
        current_disk.update(parsed)
        _atomic_write_json(
            prefs_path,
            current_disk,
            file_mode=0o600,
            restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
        )

        if parsed.get("unified_rollup") is False:
            if unified_rollup.delete_blocked_by_isolation_env(env=environ):
                unified_rollup_sync = {"action": "delete_skipped_env_isolation", "deleted": False, "error": None}
            else:
                unified_rollup_sync = unified_rollup.delete_own_rollups(
                    "agy", get_profile_canonical_root(env=environ), get_state_dir(env=environ), env=environ
                )
        elif parsed.get("unified_rollup") is True or ("profile_label" in parsed and current_disk.get("unified_rollup")):
            unified_rollup_sync = {"action": "export_needed", "enabled": True, "error": None}

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["unified_rollup_sync"] = unified_rollup_sync
    return result


def sync_preferences_on_startup(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Re-apply saved precision_speed_hooks preference to hooks.json after upgrades."""
    prefs = load_preferences(env=env, plugin_root=plugin_root)
    if prefs.get("prefs_warning"):
        return None
    if not prefs["prefs_file_exists"] and "precision_speed_hooks" not in prefs["env_overrides"]:
        return None
    desired = prefs["precision_speed_hooks"]
    on_disk = prefs["hooks_enabled_on_disk"]
    if on_disk is not None and on_disk != desired:
        return sync_hooks_json(desired, plugin_root=plugin_root, env=env)
    return None
