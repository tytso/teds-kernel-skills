#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Persistent preferences and status line setup for the token-usage plugin.

The plugin's MCP server is a Codex statusline provider. Codex uses it once
the user selects it in /statusline, which saves `tui.status_line_provider` in
config.toml. Enabling the status line here writes that same entry, on request
only, changing no other line, and saves any provider it replaces so that
disabling restores it.
"""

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
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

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

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "statusline": False,
    "prompt_titles": True,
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
HOST_CONFIG_KEYS = frozenset({"cli_bin", "disable_self_update", "model_catalog"})
LOCK_FILENAME = ".settings.lock"
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"
PREFS_FILENAME = "preferences.json"
# The MCP server name in .mcp.json and the statusline tool it advertises.
STATUSLINE_SERVER = "token-usage-mcp"
STATUSLINE_TOOL = "token_usage_statusline"
_BARE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
MAX_SETTINGS_BYTES = 4 * 1024 * 1024
MAX_PREFS_BYTES = 256 * 1024
MAX_HOST_CONFIG_BYTES = 64 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n"})
_EXCERPT_POLICY_KEYS = frozenset(DEFAULT_PROMPT_EXCERPT_POLICY.keys())
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_PROFILE_LABEL_RE = re.compile(r"^[0-9A-Za-z ._-]{1,32}$")


def parse_bool_value(value: Any) -> bool:
    """Parse a boolean or a common string spelling of one."""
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


def env_flag(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    environ = env if env is not None else os.environ
    raw = environ.get(name)
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return parse_bool_value(raw)
    except ValueError:
        return False


def validate_profile_label(value: Any) -> str:
    """Validate optional profile_label (empty clears; else 1-32 safe chars)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("profile_label must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if _CONTROL_CHARS_RE.search(cleaned) or not _PROFILE_LABEL_RE.fullmatch(cleaned):
        raise ValueError(
            "profile_label must be 1-32 characters matching letters, digits, space, '.', '_', or '-'."
        )
    return cleaned


def _coerce_stored_profile_label(raw: Any) -> str:
    try:
        return validate_profile_label(raw)
    except ValueError:
        return ""


def _expand_user_path(raw: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    text = raw.strip()
    if text == "~":
        return str(_resolve_home_dir(env=env))
    if text.startswith("~/") or text.startswith("~\\"):
        rest = text[2:]
        if rest.startswith(("/", "\\")):
            return None
        return str(_resolve_home_dir(env=env) / rest)
    if text.startswith("~"):
        return None
    return text


def _validated_abs_dir_env(
    raw: Optional[str],
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Path]:
    """Validate an absolute directory path from an env var; reject '${', control chars, UNC, relative."""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or "${" in val or len(val) > 1024 or unified_rollup._has_unsafe_path_chars(val):
        return None
    expanded = _expand_user_path(val, env=env)
    if expanded is None or not unified_rollup._is_strict_abs_path(expanded):
        return None
    return Path(os.path.abspath(expanded))


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    return unified_rollup._is_reparse_or_symlink(st)


def _resolve_home_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    environ = env if env is not None else os.environ
    for key in ("HOME", "USERPROFILE"):
        val = environ.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())
    drive, path = environ.get("HOMEDRIVE"), environ.get("HOMEPATH")
    if isinstance(drive, str) and isinstance(path, str) and drive.strip() and path.strip():
        return Path(drive.strip() + path.strip())
    return Path.home()


def get_plugin_root(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if plugin_root is not None:
        return Path(plugin_root).expanduser().resolve()
    environ = env if env is not None else os.environ
    for key in ("TOKEN_USAGE_PLUGIN_ROOT", "PLUGIN_ROOT"):
        raw = environ.get(key)
        if isinstance(raw, str) and raw.strip() and "${" not in raw:
            return Path(raw.strip()).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


# Set by the admin CLI's --plugin-data option; see explicit_plugin_data_blocks_rollup().
EXPLICIT_PLUGIN_DATA_ENV = "_TOKEN_USAGE_EXPLICIT_PLUGIN_DATA"
EXPLICIT_PLUGIN_DATA_ROLLUP_NOTE = (
    "--plugin-data names a separate state directory, so this profile's real rollup was left alone. "
    "Set TOKEN_USAGE_ROLLUP_DIR to use a separate rollup directory as well."
)

# Stands in for a directory when a profile variable is invalid. Nothing can be
# created or read below the null device, so code that forgets to check
# get_profile_isolation_warning() fails instead of using the default profile.
_INVALID_PROFILE_DIR = Path(os.path.abspath(os.devnull)) / "token-usage-invalid-profile"


def _plugin_data_env(env: Mapping[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (variable, value) of the plugin data override in effect, or (None, None).

    Our .mcp.json sets TOKEN_USAGE_PLUGIN_DATA to "${PLUGIN_DATA}", and Codex
    versions that don't expand it pass that text through, so it means unset.
    """
    for key in ("TOKEN_USAGE_PLUGIN_DATA", "PLUGIN_DATA"):
        raw = env.get(key)
        if isinstance(raw, str) and raw.strip() and raw.strip() != "${PLUGIN_DATA}":
            return key, raw
    return None, None


def get_profile_isolation_warning(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return why this profile can't be identified, or None if its variables are valid.

    Never resolve a relative path instead: the MCP server and the CLI run in
    different directories, and a repository could capture the plugin's state.
    """
    environ = env if env is not None else os.environ
    for key, raw in (("CODEX_HOME", environ.get("CODEX_HOME")), _plugin_data_env(environ)):
        if isinstance(raw, str) and raw.strip() and _validated_abs_dir_env(raw, env=environ) is None:
            return (
                f"{key} is not a safe absolute path, so token-usage can't tell which profile "
                "this is and won't fall back to the default one. Set it to an absolute path or unset it."
            )
    return None


def require_valid_profile(env: Optional[Mapping[str, str]] = None) -> None:
    """Raise ValueError if a profile variable is invalid."""
    warning = get_profile_isolation_warning(env=env)
    if warning is not None:
        raise ValueError(warning)


def _is_same_dir(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))


def env_for_config_dir(app_data_dir: str, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return env retargeted at the profile an --app-data-dir option names."""
    environ = dict(env if env is not None else os.environ)
    home = _validated_abs_dir_env(app_data_dir, env=environ)
    if home is None:
        raise ValueError(f"--app-data-dir must be a safe absolute path (got {app_data_dir!r}).")
    if _is_same_dir(home, get_codex_home(env=environ)):
        return environ
    environ["CODEX_HOME"] = str(home)
    # An inherited state directory belongs to another profile.
    environ.pop("TOKEN_USAGE_PLUGIN_DATA", None)
    environ.pop("PLUGIN_DATA", None)
    return environ


def get_codex_home(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the active Codex home (validated CODEX_HOME or ~/.codex)."""
    environ = env if env is not None else os.environ
    ch = _validated_abs_dir_env(environ.get("CODEX_HOME"), env=environ)
    if ch is not None:
        return ch
    if (environ.get("CODEX_HOME") or "").strip():
        return _INVALID_PROFILE_DIR
    return _resolve_home_dir(env=environ) / ".codex"


def is_default_codex_profile(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff CODEX_HOME is unset or resolves canonically to ~/.codex."""
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return False
    raw = environ.get("CODEX_HOME")
    if not isinstance(raw, str) or not raw.strip():
        return True
    ch = _validated_abs_dir_env(raw, env=environ)
    if ch is None:
        return False
    default_dir = _resolve_home_dir(env=environ) / ".codex"
    return os.path.normcase(os.path.realpath(str(ch))) == os.path.normcase(
        os.path.realpath(str(default_dir))
    )


def get_profile_canonical_root(env: Optional[Mapping[str, str]] = None) -> str:
    """Return the root path that identifies this profile's unified rollup, or '' if it is invalid.

    Leave the plugin data directory out: it holds state, not transcripts, so
    including it would give one set of transcripts two rollups.
    """
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return ""
    return unified_rollup.canonicalize_root(get_codex_home(env=environ), env=environ)


def explicit_plugin_data_blocks_rollup(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True if --plugin-data names a scratch state directory for the real profile.

    The rollup is identified by the profile root alone, so exporting or deleting
    with another state directory's history would replace or remove the real one.
    Only the admin CLI sets this marker: a host may pass an unusual directory.
    """
    environ = env if env is not None else os.environ
    if not environ.get(EXPLICIT_PLUGIN_DATA_ENV) or (environ.get("TOKEN_USAGE_ROLLUP_DIR") or "").strip():
        return False
    std_parent = unified_rollup.canonicalize_root(get_codex_home(env=environ) / "plugins" / "data", env=environ)
    pd_canon = unified_rollup.canonicalize_root(get_plugin_data_dir(env=environ), env=environ)
    return not pd_canon.startswith(std_parent.rstrip(os.sep) + os.sep)


def rollup_isolated_by_env(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True if this environment must not delete the real profile's rollup."""
    return unified_rollup.delete_blocked_by_isolation_env(env=env) or explicit_plugin_data_blocks_rollup(env=env)


def get_plugin_data_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the profile's plugin data directory (an unusable path if the profile is invalid)."""
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return _INVALID_PROFILE_DIR
    pd = _validated_abs_dir_env(_plugin_data_env(environ)[1], env=environ)
    if pd is not None:
        return pd
    return get_codex_home(env=environ) / "plugins" / "data" / "token-usage"


def get_state_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Alias for the active profile's isolated state directory."""
    return get_plugin_data_dir(env=env)


def get_reports_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the only directory --output may write to. It holds no plugin state."""
    return get_plugin_data_dir(env=env) / "reports"


def get_preferences_path(env: Optional[Mapping[str, str]] = None) -> Path:
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_PREFS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        expanded = _expand_user_path(explicit, env=environ)
        if expanded is not None:
            return Path(expanded)
    return get_plugin_data_dir(env=environ) / PREFS_FILENAME


def get_host_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the CLI-managed per-profile host.json path."""
    return get_state_dir(env=env) / "host.json"


def get_codex_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """The Codex config.toml the TUI reads `tui.status_line_provider` from."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_CODEX_CONFIG_FILE")
    if isinstance(explicit, str) and explicit.strip():
        expanded = _expand_user_path(explicit, env=environ)
        if expanded is not None:
            return Path(expanded)
    return get_codex_home(env=environ) / "config.toml"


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


def _validate_host_config_partial(data: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Validate host.json per key so one stale path does not drop valid sibling overrides."""
    if not isinstance(data, Mapping):
        return {}, ["host.json must contain a JSON object."]
    warnings: List[str] = []
    unknown = sorted(set(data.keys()) - HOST_CONFIG_KEYS)
    if unknown:
        warnings.append(f"Ignored unknown host.json key(s): {', '.join(unknown)}.")
    validated: Dict[str, Any] = {}
    for key in ("disable_self_update", "cli_bin", "model_catalog"):
        if key not in data:
            continue
        try:
            if key == "disable_self_update":
                if not isinstance(data[key], bool):
                    raise ValueError("host.json disable_self_update must be a boolean.")
                validated[key] = data[key]
            elif key == "cli_bin":
                validated[key] = _validate_cli_bin_value(data[key])
            elif key == "model_catalog":
                validated[key] = _validate_model_catalog_value(data[key])
        except ValueError as exc:
            warnings.append(f"Ignored host.json {key} ({exc}).")
    return validated, warnings


def validate_host_config_fields(data: Mapping[str, Any]) -> Dict[str, Any]:
    """Strictly validate a host.json object; raises ValueError on unknown keys or bad values."""
    if not isinstance(data, Mapping):
        raise ValueError("host.json must contain a JSON object.")
    unknown = sorted(set(data.keys()) - HOST_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"Unknown host.json key(s): {', '.join(unknown)}")
    validated: Dict[str, Any] = {}
    if "disable_self_update" in data:
        if not isinstance(data["disable_self_update"], bool):
            raise ValueError("host.json disable_self_update must be a boolean.")
        validated["disable_self_update"] = data["disable_self_update"]
    if "cli_bin" in data:
        validated["cli_bin"] = _validate_cli_bin_value(data["cli_bin"])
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


def load_host_config(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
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
        validated, warnings = _validate_host_config_partial(parsed)
        result["overrides"] = validated
        if warnings:
            result["warning"] = " ".join(warnings)
        return result
    except FileNotFoundError:
        result["exists"] = False
        return result
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        result["warning"] = f"Ignored host.json: {exc}"
        result["overrides"] = {}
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
    clear_keys: Optional[Iterable[str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Atomically write validated overrides into per-profile host.json (CLI admin only)."""
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Configuration writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)
    clear_tuple = tuple(clear_keys or ())
    unknown = sorted((set(updates.keys()) | set(clear_tuple)) - HOST_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"Unknown host.json key(s): {', '.join(unknown)}")
    state_dir = get_state_dir(env=environ)
    host_path = state_dir / "host.json"
    with _settings_lock(env=environ, lock_dir=host_path.parent):
        raw_existing = _read_raw_host_json_for_write(host_path)
        validated_updates = validate_host_config_fields(updates)
        merged: Dict[str, Any] = {k: v for k, v in raw_existing.items() if k in HOST_CONFIG_KEYS}
        for k in clear_tuple:
            merged.pop(k, None)
        merged.update(validated_updates)
        validated_all, _ = _validate_host_config_partial(merged)
        for k, v in validated_updates.items():
            validated_all[k] = v
        if not validated_all:
            if os.path.lexists(str(host_path)):
                lst = os.lstat(str(host_path))
                if not _is_reparse_or_symlink(lst) and stat.S_ISREG(lst.st_mode):
                    os.unlink(str(host_path))
        else:
            _atomic_write_json(host_path, validated_all, file_mode=0o600, restrict_parent_dir=True)
    return load_host_config(env=environ)


def host_config_env(env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return an env dict merging validated host.json overrides under explicit env vars."""
    environ = env if env is not None else os.environ
    merged: Dict[str, str] = {str(k): str(v) for k, v in environ.items()}
    if get_profile_isolation_warning(env=environ) is not None:
        # host.json, which may forbid these, can't be found: don't assume it allows them.
        merged["TOKEN_USAGE_DISABLE_SELF_UPDATE"] = "1"
        merged["_TOKEN_USAGE_INVALID_PROFILE"] = "1"
        merged["TOKEN_USAGE_UPDATE_STATE_DIR"] = str(_INVALID_PROFILE_DIR)
        return merged
    state_dir = get_state_dir(env=environ)
    if (merged.get("TOKEN_USAGE_UPDATE_STATE_DIR") or "").strip():
        merged["_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT"] = "1"
    else:
        merged.pop("_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT", None)
        merged["TOKEN_USAGE_UPDATE_STATE_DIR"] = str(state_dir / "update")

    hc = load_host_config(env=environ)
    ov = hc.get("overrides") or {}
    if ov.get("disable_self_update") and not (merged.get("TOKEN_USAGE_DISABLE_SELF_UPDATE") or "").strip():
        merged["TOKEN_USAGE_DISABLE_SELF_UPDATE"] = "1"
        merged["_TOKEN_USAGE_HOST_DISABLE_SELF_UPDATE"] = "1"
    if ov.get("cli_bin") and not any(
        (merged.get(k) or "").strip() for k in ("TOKEN_USAGE_CODEX_BIN", "CODEX_BIN")
    ):
        merged["TOKEN_USAGE_CODEX_BIN"] = str(ov["cli_bin"])
    return merged


def get_host_model_catalog_path(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return the validated host.json model_catalog path, if configured."""
    ov = load_host_config(env=env).get("overrides") or {}
    val = ov.get("model_catalog")
    return str(val) if isinstance(val, str) and val else None


def _quote_cmd_arg(val: str) -> str:
    if os.name == "nt":
        escaped = val.replace('"', '\\"')
        return f'"{escaped}"'
    return shlex.quote(val)


def build_admin_commands(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, str]:
    """Build portable shell commands for scripts/token_usage_admin.py targeting this profile."""
    environ = env if env is not None else os.environ
    script = str(get_plugin_root(plugin_root=plugin_root, env=environ) / "scripts" / "token_usage_admin.py")
    py = "python" if os.name == "nt" else "python3"
    base = f"{py} {_quote_cmd_arg(script)}"
    if not is_default_codex_profile(env=environ):
        ch = str(get_codex_home(env=environ))
        base += f" --app-data-dir {_quote_cmd_arg(ch)}"
    for k in ("TOKEN_USAGE_PLUGIN_DATA", "PLUGIN_DATA"):
        pd = _validated_abs_dir_env(environ.get(k), env=environ)
        if pd is not None:
            default_pd = get_codex_home(env=environ) / "plugins" / "data" / "token-usage"
            if os.path.normcase(os.path.realpath(str(pd))) != os.path.normcase(os.path.realpath(str(default_pd))):
                base += f" --plugin-data {_quote_cmd_arg(str(pd))}"
            break
    return {
        "script_path": script,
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


def get_statusline_server_name(env: Optional[Mapping[str, str]] = None) -> str:
    environ = env if env is not None else os.environ
    raw = environ.get("TOKEN_USAGE_STATUSLINE_SERVER")
    if isinstance(raw, str) and _BARE_NAME_RE.match(raw.strip()):
        return raw.strip()
    return STATUSLINE_SERVER


def build_statusline_selection(env: Optional[Mapping[str, str]] = None) -> str:
    """The TOML inline table that selects this plugin's statusline provider."""
    return (
        f'{{ server = "{get_statusline_server_name(env=env)}", '
        f'tool = "{STATUSLINE_TOOL}" }}'
    )


def _is_our_selection(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return re.search(r'tool\s*=\s*["\']' + re.escape(STATUSLINE_TOOL) + r'["\']', value) is not None


_TABLE_HEADER_RE = re.compile(r"^\s*\[\[?\s*[^\]]+\]\]?\s*(?:#.*)?$")
_TUI_HEADER_RE = re.compile(r"^\s*\[\s*tui\s*\]\s*(?:#.*)?$")
_PROVIDER_KEY_RE = re.compile(r"^(?P<indent>\s*)status_line_provider\s*=\s*(?P<value>.*?)\s*$")
_DOTTED_PROVIDER_RE = re.compile(
    r"^\s*(?:tui\s*\.\s*status_line_provider\s*=|\[\s*tui\s*\.\s*status_line_provider\s*\])"
)


def _scan_toml_line_state(line: str, bracket_depth: int, ml_quote: Optional[str]) -> Tuple[int, Optional[str]]:
    """Advance bracket/brace depth and multiline-string quote state across one TOML line."""
    i = 0
    n = len(line)
    while i < n:
        if ml_quote is not None:
            if ml_quote == '"""' and line[i] == "\\":
                i += 2
                continue
            if line[i : i + 3] == ml_quote:
                ml_quote = None
                i += 3
                continue
            i += 1
            continue
        ch = line[i]
        if ch == "#":
            break
        if line[i : i + 3] in ('"""', "'''"):
            ml_quote = line[i : i + 3]
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            i += 1
            while i < n and line[i] != "'":
                i += 1
            i += 1
            continue
        if ch in ("[", "{"):
            bracket_depth += 1
        elif ch in ("]", "}") and bracket_depth > 0:
            bracket_depth -= 1
        i += 1
    return bracket_depth, ml_quote


def _parse_toml_provider(text: str) -> Any:
    """Use tomllib (Python 3.11+) when available to inspect tui.status_line_provider authoritatively."""
    try:
        import tomllib
    except ImportError:
        return None
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    tui = parsed.get("tui")
    if isinstance(tui, Mapping):
        return tui.get("status_line_provider")
    return None


def _is_our_parsed_provider(prov: Any) -> bool:
    return isinstance(prov, Mapping) and prov.get("tool") == STATUSLINE_TOOL


def _read_config_text(config_path: Path) -> Optional[str]:
    """Read config.toml; None when absent; raise on anything unsafe."""
    if os.path.lexists(str(config_path)) and _is_reparse_or_symlink(os.lstat(str(config_path))):
        raise OSError(f"Refusing to modify symlinked config file {config_path}")
    if not config_path.exists():
        return None
    if not config_path.is_file():
        raise OSError(f"Config path is not a regular file: {config_path}")
    if config_path.stat().st_size > MAX_SETTINGS_BYTES:
        raise OSError(f"Config file is unexpectedly large: {config_path}")
    return config_path.read_text(encoding="utf-8")


def _is_restorable_provider(value: Any) -> bool:
    """Return True if a saved provider is one TOML value on one line.

    preferences.json may be damaged or hand-edited. Pasting more than that
    into config.toml would add keys or tables of its own.
    """
    if not isinstance(value, str) or not value.strip() or not value.strip().replace("\t", " ").isprintable():
        return False
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover - older Pythons skip the check
        return True
    try:
        return set(tomllib.loads(f"provider = {value.strip()}")) == {"provider"}
    except tomllib.TOMLDecodeError:
        return False


def _find_provider(lines: List[str]) -> Dict[str, Any]:
    """Locate the [tui] table and its status_line_provider line, respecting multiline arrays/strings."""
    found: Dict[str, Any] = {"tui": None, "tui_end": None, "line": None, "value": None, "other_form": False}
    in_tui = False
    bracket_depth = 0
    ml_quote: Optional[str] = None
    for idx, line in enumerate(lines):
        at_top_level = bracket_depth == 0 and ml_quote is None
        if at_top_level:
            if _DOTTED_PROVIDER_RE.match(line):
                found["other_form"] = True
            if _TABLE_HEADER_RE.match(line):
                if in_tui:
                    found["tui_end"] = idx
                    in_tui = False
                if _TUI_HEADER_RE.match(line) and found["tui"] is None:
                    found["tui"] = idx
                    in_tui = True
                continue
            if in_tui:
                match = _PROVIDER_KEY_RE.match(line)
                if match and found["line"] is None:
                    found["line"] = idx
                    found["value"] = match.group("value")
        bracket_depth, ml_quote = _scan_toml_line_state(line, bracket_depth, ml_quote)
        if found["line"] == idx and (bracket_depth != 0 or ml_quote is not None):
            # The value continues on later lines, which a one-line edit would orphan.
            found.update(line=None, value=None, other_form=True)
    if in_tui:
        found["tui_end"] = len(lines)
    return found


def _read_statusline_state(config_path: Path) -> Dict[str, Any]:
    state: Dict[str, Any] = {"enabled_on_disk": None, "command_on_disk": None}
    try:
        text = _read_config_text(config_path)
    except (OSError, ValueError, UnicodeDecodeError):
        return state
    found = _find_provider((text or "").splitlines())
    state["command_on_disk"] = found["value"]
    is_ours = _is_our_selection(found["value"])
    if not is_ours and text:
        parsed_prov = _parse_toml_provider(text)
        if _is_our_parsed_provider(parsed_prov):
            is_ours = True
    state["enabled_on_disk"] = is_ours
    return state


def _validate_toml(text: str) -> None:
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover - older Pythons skip the check
        return
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"edited config.toml would not parse: {exc}") from exc


def _is_path_writable(target: Path) -> bool:
    try:
        if target.exists():
            return os.access(target, os.W_OK) and os.access(target.parent, os.W_OK)
        parent = target.parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        return parent.is_dir() and os.access(parent, os.W_OK)
    except OSError:
        return False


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
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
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
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str, file_mode: int) -> None:
    if os.path.lexists(str(path)):
        try:
            if _is_reparse_or_symlink(os.lstat(str(path))):
                raise OSError(f"Refusing to write through symlink: {path}")
        except FileNotFoundError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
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
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def sync_codex_statusline(
    enabled: bool,
    env: Optional[Mapping[str, str]] = None,
    previous_statusline: Any = None,
) -> Dict[str, Any]:
    """Select or deselect this plugin as the Codex TUI statusline provider.

    Edits only the `status_line_provider` line of the `[tui]` table in
    config.toml, leaving every other line as it was. Enabling over another
    provider returns its value in `saved_previous` for the caller to keep.
    Disabling touches the file only when the current provider is this
    plugin's, restoring `previous_statusline` if given.
    """
    environ = env if env is not None else os.environ
    config_path = get_codex_config_path(env=environ)
    selection = build_statusline_selection(env=environ)
    target = bool(enabled)
    result: Dict[str, Any] = {
        "synced": False,
        "changed": False,
        "settings_path": str(config_path),
        "command": f"status_line_provider = {selection}",
        "enabled": target,
        "restored_previous": False,
        "saved_previous": None,
        "clear_previous": False,
        "error": None,
    }
    try:
        text = _read_config_text(config_path)
        existing_mode = (config_path.stat().st_mode & 0o777) if text is not None else 0o600
        if text is None:
            if not target:
                result["synced"] = True
                return result
            text = ""
        lines = text.splitlines()
        found = _find_provider(lines)
        current = found["value"]
        current_is_ours = _is_our_selection(current)
        if found["other_form"] and not current_is_ours:
            result["error"] = (
                f"{config_path} sets tui.status_line_provider in a form this plugin does not "
                "edit; change it by hand or pick the provider in /statusline."
            )
            return result

        new_line = f"status_line_provider = {selection}"
        if target:
            if current_is_ours and current == selection:
                result["synced"] = True
                return result
            if current is not None and not current_is_ours:
                result["saved_previous"] = current
            if found["line"] is not None:
                indent = _PROVIDER_KEY_RE.match(lines[found["line"]]).group("indent")
                lines[found["line"]] = indent + new_line
            elif found["tui"] is not None:
                lines.insert(found["tui"] + 1, new_line)
            else:
                if lines and lines[-1].strip():
                    lines.append("")
                lines.extend(["[tui]", new_line])
        else:
            if not current_is_ours:
                parsed_prov = _parse_toml_provider(text)
                if _is_our_parsed_provider(parsed_prov):
                    result["error"] = (
                        f"{config_path} sets tui.status_line_provider in a form this plugin could not "
                        "safely edit; remove it by hand."
                    )
                    return result
                # Never remove a provider this plugin did not select.
                result["synced"] = True
                return result
            if _is_restorable_provider(previous_statusline):
                indent = _PROVIDER_KEY_RE.match(lines[found["line"]]).group("indent")
                lines[found["line"]] = f"{indent}status_line_provider = {previous_statusline.strip()}"
                result["restored_previous"] = True
            else:
                del lines[found["line"]]
            result["clear_previous"] = True
        new_text = "\n".join(lines) + "\n"
        _validate_toml(new_text)
        _atomic_write_text(config_path, new_text, existing_mode)
        result["changed"] = True
        result["synced"] = True
        return result
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        result["error"] = str(exc)
        return result


@contextmanager
def _settings_lock(
    env: Optional[Mapping[str, str]] = None,
    *,
    lock_dir: Optional[Path] = None,
    timeout: float = 10.0,
) -> Iterator[None]:
    """Serialize preference and config.toml read-modify-write cycles portably (POSIX & Windows)."""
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


def _read_stored_checked(prefs_path: Path) -> Tuple[Dict[str, Any], Optional[str]]:
    """Read preferences.json safely, returning (data, warning). Malformed/symlink/hardlink -> fail closed."""
    if not os.path.lexists(str(prefs_path)):
        return {}, None
    try:
        lst = os.lstat(str(prefs_path))
    except OSError as exc:
        return {}, f"Could not inspect {prefs_path}: {exc}"
    if _is_reparse_or_symlink(lst):
        return {}, f"Ignored symlinked preferences file {prefs_path}; failing closed."
    if not stat.S_ISREG(lst.st_mode):
        return {}, f"Ignored non-regular preferences file {prefs_path}; failing closed."
    if lst.st_nlink != 1:
        return {}, f"Ignored hard-linked preferences file {prefs_path}; failing closed."
    if lst.st_size > MAX_PREFS_BYTES:
        return {}, f"Ignored oversized preferences file {prefs_path} (>{MAX_PREFS_BYTES} bytes); failing closed."
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(prefs_path), flags)
    except OSError as exc:
        return {}, f"Could not read {prefs_path}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_PREFS_BYTES:
            return {}, f"Ignored invalid preferences file {prefs_path}; failing closed."
        raw_bytes = b""
        while len(raw_bytes) <= MAX_PREFS_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            raw_bytes += chunk
        if len(raw_bytes) > MAX_PREFS_BYTES:
            return {}, f"Ignored oversized preferences file {prefs_path}; failing closed."
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, f"Malformed preferences file {prefs_path} ({exc}); failing closed."
    finally:
        os.close(fd)
    if not isinstance(parsed, Mapping):
        return {}, f"Malformed preferences file {prefs_path} (expected JSON object); failing closed."
    return dict(parsed), None


def _read_stored(prefs_path: Path) -> Dict[str, Any]:
    data, _warn = _read_stored_checked(prefs_path)
    return data


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Effective preferences plus on-disk status line, host config, and rollup state."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    prefs_warning = get_profile_isolation_warning(env=environ)
    stored: Dict[str, Any] = {}
    if prefs_warning is None:
        stored, prefs_warning = _read_stored_checked(prefs_path)
    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    if prefs_warning:
        effective["prompt_titles"] = False
    else:
        for key in ALLOWED_PREF_KEYS:
            if isinstance(stored.get(key), bool):
                effective[key] = stored[key]

    excerpt_policy = (
        dict(DEFAULT_PROMPT_EXCERPT_POLICY)
        if prefs_warning
        else _coerce_stored_excerpt_policy(stored.get("prompt_excerpt_policy"))
    )
    unified_disabled_by_env = unified_rollup.is_unified_disabled_by_env(env=environ)
    unified_stored = False if prefs_warning else (stored.get("unified_rollup") is True)
    unified_effective = False if unified_disabled_by_env else unified_stored
    profile_label = "" if prefs_warning else _coerce_stored_profile_label(stored.get("profile_label"))

    settings_path = get_codex_config_path(env=environ)
    sl_state = _read_statusline_state(settings_path)
    if sl_state["enabled_on_disk"] is not None:
        effective["statusline"] = bool(sl_state["enabled_on_disk"])

    hc = load_host_config(env=environ)
    rollup_info = unified_rollup.resolve_rollup_dir_info(env=environ)
    # Without a valid profile, the commands would act on the default one.
    invalid_profile = get_profile_isolation_warning(env=environ) is not None
    admin_cmds = {} if invalid_profile else build_admin_commands(env=environ, plugin_root=plugin_root)

    return {
        "statusline": bool(effective["statusline"]),
        "prompt_titles": bool(effective["prompt_titles"]),
        "prompt_excerpt_policy": excerpt_policy,
        "unified_rollup": unified_effective,
        "unified_rollup_disabled_by_env": unified_disabled_by_env,
        "profile_label": profile_label,
        "rollup_dir": str(rollup_info["path"]) if rollup_info["path"] is not None else None,
        "rollup_dir_warning": rollup_info.get("error"),
        "prefs_path": str(prefs_path),
        "prefs_file_exists": prefs_path.is_file(),
        "prefs_warning": prefs_warning,
        "host_config": {
            "path": hc["path"],
            "exists": hc["exists"],
            "overrides": dict(hc["overrides"]),
            "warning": hc["warning"],
        },
        "statusline_settings_path": str(settings_path),
        "statusline_provider": build_statusline_selection(env=environ),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": _is_path_writable(settings_path),
        "previous_statusline_saved": isinstance(stored.get(PREVIOUS_STATUSLINE_META_KEY), str),
        "writes_disabled": env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ),
        "admin_commands": admin_cmds,
    }


def _load_disk_record(stored: Mapping[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            current[key] = stored[key]
    if "prompt_excerpt_policy" in stored:
        current["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
    if isinstance(stored.get("unified_rollup"), bool):
        current["unified_rollup"] = stored["unified_rollup"]
    lbl = _coerce_stored_profile_label(stored.get("profile_label"))
    if lbl:
        current["profile_label"] = lbl
    prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
    return current, (prev if isinstance(prev, str) else None)


def save_preferences(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, persist and apply benign UI/status-line preference updates."""
    if not isinstance(updates, Mapping):
        raise ValueError("Preferences update must be a mapping.")
    unknown = sorted(set(updates) - ALLOWED_PREF_KEYS)
    if unknown:
        raise ValueError(
            f"Unknown preference key(s): {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(ALLOWED_PREF_KEYS))}"
        )
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)
    parsed_updates = {key: parse_bool_value(val) for key, val in updates.items()}

    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        stored, warn = _read_stored_checked(prefs_path)
        if warn:
            raise ValueError(f"Refusing to overwrite invalid preferences file: {warn}")
        current, previous_statusline = _load_disk_record(stored)
        current.update(parsed_updates)

        statusline_sync: Optional[Dict[str, Any]] = None
        if "statusline" in parsed_updates:
            statusline_sync = sync_codex_statusline(
                current["statusline"],
                env=environ,
                previous_statusline=previous_statusline,
            )
            if statusline_sync.get("synced"):
                if isinstance(statusline_sync.get("saved_previous"), str):
                    previous_statusline = statusline_sync["saved_previous"]
                elif statusline_sync.get("clear_previous"):
                    previous_statusline = None
            else:
                current["statusline"] = not current["statusline"]

        if previous_statusline is not None:
            current[PREVIOUS_STATUSLINE_META_KEY] = previous_statusline
        _atomic_write_json(
            prefs_path,
            current,
            file_mode=0o600,
            restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
        )

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["statusline_sync"] = statusline_sync
    return result


def save_security_settings(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate and persist sensitive security/policy settings (excerpt policy, unified rollup, label)."""
    if not isinstance(updates, Mapping):
        raise ValueError("Security settings update must be a mapping.")
    unknown = sorted(set(updates) - SECURITY_SETTING_KEYS)
    if unknown:
        raise ValueError(
            f"Unknown security setting key(s): {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(SECURITY_SETTING_KEYS))}"
        )
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        raise PermissionError("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    require_valid_profile(env=environ)

    parsed: Dict[str, Any] = {}
    if "prompt_excerpt_policy" in updates:
        parsed["prompt_excerpt_policy"] = validate_prompt_excerpt_policy(updates["prompt_excerpt_policy"])
    if "unified_rollup" in updates:
        want_unified = parse_bool_value(updates["unified_rollup"])
        if want_unified and unified_rollup.is_unified_disabled_by_env(env=environ):
            raise PermissionError("Unified rollup is disabled by TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP.")
        parsed["unified_rollup"] = want_unified
    if "profile_label" in updates:
        parsed["profile_label"] = validate_profile_label(updates["profile_label"])

    prefs_path = get_preferences_path(env=environ)
    unified_rollup_sync: Optional[Dict[str, Any]] = None
    with _settings_lock(env=environ):
        stored, warn = _read_stored_checked(prefs_path)
        if warn:
            raise ValueError(f"Refusing to overwrite invalid preferences file: {warn}")
        current, previous_statusline = _load_disk_record(stored)
        if "prompt_excerpt_policy" in parsed:
            current["prompt_excerpt_policy"] = parsed["prompt_excerpt_policy"]
        if "unified_rollup" in parsed:
            current["unified_rollup"] = parsed["unified_rollup"]
        if "profile_label" in parsed:
            if parsed["profile_label"]:
                current["profile_label"] = parsed["profile_label"]
            else:
                current.pop("profile_label", None)
        if previous_statusline is not None:
            current[PREVIOUS_STATUSLINE_META_KEY] = previous_statusline
        _atomic_write_json(
            prefs_path,
            current,
            file_mode=0o600,
            restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
        )

        if parsed.get("unified_rollup") is False:
            if rollup_isolated_by_env(env=environ):
                unified_rollup_sync = {
                    "action": "delete_skipped_env_isolation",
                    "deleted": False,
                    "removed_active": False,
                    "removed_archives": 0,
                    "error": None,
                }
            else:
                unified_rollup_sync = unified_rollup.delete_own_rollups(
                    "codex", get_profile_canonical_root(env=environ), get_state_dir(env=environ), env=environ
                )
        elif parsed.get("unified_rollup") is True:
            unified_rollup_sync = {"enabled": True, "error": None}
        elif "profile_label" in parsed:
            unified_rollup_sync = {
                "enabled": current.get("unified_rollup") is True,
                "profile_label": parsed["profile_label"],
                "error": None,
            }

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["unified_rollup_sync"] = unified_rollup_sync
    return result
