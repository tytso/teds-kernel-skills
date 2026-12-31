#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Persistent preferences and status line setup for the token-usage plugin.

Claude Code plugins cannot install a status line themselves, so enabling it
means writing a `statusLine` entry to the user's Claude Code settings file.
This module does that on request only, keeps every other setting, and saves
any status line it replaces so that disabling restores it.

Claude Desktop asks for permission, with only "Allow once", every time the
panel calls one of this plugin's tools: each refresh, each live-update poll,
and opening Preferences. Allow rules in settings.json stop that. Plugins
cannot declare them, so the MCP server adds rules for the plugin's read-only
tools when it first starts after an install or update
(`ensure_panel_permissions`), and the next report announces it. The
`panel_permissions` preference removes them, and once it is off they are
not added again. The tools that change settings or install updates are
left to prompt.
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
SECURITY_SETTING_KEYS = frozenset(
    {
        "prompt_excerpt_policy",
        "panel_permissions",
        "detailed_panel_permissions",
        "unified_rollup",
        "profile_label",
    }
)
HOST_CONFIG_KEYS = frozenset({"cli_bin", "disable_self_update", "model_catalog"})
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"
STATUSLINE_COMMAND_META_KEY = "_statusline_command"
PANEL_PERMISSIONS_VERSION_KEY = "_panel_permissions_version"
PANEL_PERMISSIONS_NOTICE_KEY = "_panel_permissions_notice"
PANEL_PERMISSIONS_OPT_IN_KEY = "_panel_permissions_opt_in"
PANEL_PERMISSIONS_ADDED_RULES_KEY = "_panel_permissions_added_rules"
PANEL_PERMISSIONS_APPROVED_RULES_KEY = "_panel_permissions_approved_rules"
DETAILED_PERMISSIONS_OPT_IN_KEY = "_detailed_panel_permissions_opt_in"
DETAILED_PERMISSIONS_ADDED_RULES_KEY = "_detailed_panel_permissions_added_rules"
LEGACY_CLEANUP_DONE_KEY = "_legacy_panel_permissions_cleaned"

# Claude Code names a plugin's MCP tools mcp__plugin_<plugin>_<server>__<tool>.
MCP_TOOL_PREFIX = "mcp__plugin_token-usage_token-usage-mcp__"
SAFE_PANEL_PERMISSION_RULES = tuple(
    MCP_TOOL_PREFIX + tool
    for tool in (
        "get_conversation_token_usage",
        "get_token_usage_breakdown",
        "get_token_usage_leaderboard",
        "get_token_usage_preferences",
        "check_token_usage_plugin_update",
    )
)
PANEL_PERMISSION_RULES = SAFE_PANEL_PERMISSION_RULES
DETAILED_PANEL_PERMISSION_RULES = (
    MCP_TOOL_PREFIX + "get_detailed_token_breakdown",
)
LOCK_FILENAME = ".settings.lock"
PREFS_FILENAME = "preferences.json"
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
    raw = environ.get("CLAUDE_PLUGIN_ROOT")
    if isinstance(raw, str) and raw.strip():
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


def get_profile_isolation_warning(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return why this profile can't be identified, or None if its variables are valid.

    Never resolve a relative path instead: the MCP server and the CLI run in
    different directories, and a repository could capture the plugin's state.
    """
    environ = env if env is not None else os.environ
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_DATA"):
        raw = environ.get(key)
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
    cfg = _validated_abs_dir_env(app_data_dir, env=environ)
    if cfg is None:
        raise ValueError(f"--app-data-dir must be a safe absolute path (got {app_data_dir!r}).")
    if _is_same_dir(cfg, get_claude_config_dir(env=environ)):
        return environ
    environ["CLAUDE_CONFIG_DIR"] = str(cfg)
    # An inherited state directory belongs to another profile.
    environ.pop("CLAUDE_PLUGIN_DATA", None)
    return environ


def get_claude_config_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the active Claude config root (validated CLAUDE_CONFIG_DIR or ~/.claude)."""
    environ = env if env is not None else os.environ
    cfg = _validated_abs_dir_env(environ.get("CLAUDE_CONFIG_DIR"), env=environ)
    if cfg is not None:
        return cfg
    if (environ.get("CLAUDE_CONFIG_DIR") or "").strip():
        return _INVALID_PROFILE_DIR
    return _resolve_home_dir(env=environ) / ".claude"


def is_default_claude_profile(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff CLAUDE_CONFIG_DIR is unset or resolves canonically to ~/.claude."""
    environ = env if env is not None else os.environ
    if get_profile_isolation_warning(env=environ) is not None:
        return False
    raw = environ.get("CLAUDE_CONFIG_DIR")
    if not isinstance(raw, str) or not raw.strip():
        return True
    cfg = _validated_abs_dir_env(raw, env=environ)
    if cfg is None:
        return False
    default_dir = _resolve_home_dir(env=environ) / ".claude"
    return os.path.normcase(os.path.realpath(str(cfg))) == os.path.normcase(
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
    return unified_rollup.canonicalize_root(get_claude_config_dir(env=environ), env=environ)


def explicit_plugin_data_blocks_rollup(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True if --plugin-data names a scratch state directory for the real profile.

    The rollup is identified by the profile root alone, so exporting or deleting
    with another state directory's history would replace or remove the real one.
    Only the admin CLI sets this marker: a host may pass an unusual directory.
    """
    environ = env if env is not None else os.environ
    if not environ.get(EXPLICIT_PLUGIN_DATA_ENV) or (environ.get("TOKEN_USAGE_ROLLUP_DIR") or "").strip():
        return False
    std_parent = unified_rollup.canonicalize_root(get_claude_config_dir(env=environ) / "plugins" / "data", env=environ)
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
    pd = _validated_abs_dir_env(environ.get("CLAUDE_PLUGIN_DATA"), env=environ)
    if pd is not None:
        return pd
    return get_claude_config_dir(env=environ) / "plugins" / "data" / "token-usage-teds-token-usage"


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


def get_claude_settings_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """The user settings file Claude Code reads the status line from."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_CLAUDE_SETTINGS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        expanded = _expand_user_path(explicit, env=environ)
        if expanded is not None:
            return Path(expanded)
    return get_claude_config_dir(env=environ) / "settings.json"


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
    # Explicit user env > host.json cli_bin > host-injected CLAUDE_CODE_EXECPATH.
    if ov.get("cli_bin") and not any(
        (merged.get(k) or "").strip()
        for k in ("TOKEN_USAGE_CLAUDE_BIN", "CLAUDE_BIN")
    ):
        merged["TOKEN_USAGE_CLAUDE_BIN"] = str(ov["cli_bin"])
    # Note: host.json["model_catalog"] is intentionally NOT injected into
    # TOKEN_USAGE_MODEL_CATALOG so it remains export-eligible.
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
    if not is_default_claude_profile(env=environ):
        cfg = str(get_claude_config_dir(env=environ))
        base += f" --app-data-dir {_quote_cmd_arg(cfg)}"
    pd = _validated_abs_dir_env(environ.get("CLAUDE_PLUGIN_DATA"), env=environ)
    if pd is not None:
        default_pd = get_claude_config_dir(env=environ) / "plugins" / "data" / "token-usage-teds-token-usage"
        if os.path.normcase(os.path.realpath(str(pd))) != os.path.normcase(os.path.realpath(str(default_pd))):
            base += f" --plugin-data {_quote_cmd_arg(str(pd))}"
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


def get_statusline_script_path(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    return get_plugin_root(plugin_root=plugin_root, env=env) / "scripts" / "statusline.py"


def build_statusline_command(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    script_path = str(get_statusline_script_path(plugin_root=plugin_root, env=env))
    if os.name == "nt":
        return f'python "{script_path}"'
    return f"python3 {shlex.quote(script_path)}"


_CLAUDE_STATUSLINE_PATH_RE = re.compile(
    r"(?:^|/)(?:teds-token-usage/(?:releases/[^/]+|token-usage/[^/]+)|(?:claude|agy|codex)-token-usage-[^/]+|token-usage)/scripts/statusline\.py$"
)
_SHELL_META_RE = re.compile(r"[|;&\n\r`<>]|\$\(")
_PYTHON_BIN_RE = re.compile(r"^python(?:3(?:\.\d+)?)?(?:\.exe)?$", re.IGNORECASE)


def _is_our_statusline_command(
    command: Any,
    script_path: Path,
    *,
    saved_command: Optional[str] = None,
) -> bool:
    """Return True only when command is strictly this plugin's own statusLine command.

    Matches either the exact persisted ``_statusline_command`` or a complete
    two-token ``python[3] <managed-or-reviewed-statusline.py>`` invocation
    with no shell pipelines, chaining, or wrappers.
    """
    if not isinstance(command, str) or not command.strip():
        return False
    stripped = command.strip()
    if isinstance(saved_command, str) and saved_command.strip() and stripped == saved_command.strip():
        return True
    if _SHELL_META_RE.search(stripped):
        return False
    try:
        tokens = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return False
    if len(tokens) != 2:
        return False
    exe_base = os.path.basename(tokens[0].replace("\\", "/"))
    if not _PYTHON_BIN_RE.fullmatch(exe_base):
        return False
    target = tokens[1].strip('"').strip("'")
    norm_target = os.path.normcase(os.path.normpath(target)).replace("\\", "/")
    norm_script = os.path.normcase(os.path.normpath(str(script_path))).replace("\\", "/")
    if norm_target == norm_script:
        return True
    return bool(_CLAUDE_STATUSLINE_PATH_RE.search(norm_target))


def _is_active_managed_claude_root(
    plugin_root: Optional[Path],
    env: Mapping[str, str],
) -> bool:
    """Return True only when plugin_root is inside Claude's managed cache or local marketplace."""
    try:
        root = get_plugin_root(plugin_root=plugin_root, env=env).resolve()
        cfg = get_claude_config_dir(env=env).resolve()
    except (OSError, ValueError):
        return False
    managed_bases = (
        cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage",
        cfg / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases",
    )
    for base in managed_bases:
        try:
            root.relative_to(base.resolve())
            return True
        except (OSError, ValueError):
            continue
    return False


def ensure_claude_statusline_synced(
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Re-point an existing token-usage statusLine to the active managed plugin root on startup.

    Honors ``TOKEN_USAGE_DISABLE_PREFS_WRITE``, ``get_profile_isolation_warning()``,
    custom user statusLine commands/pipelines, and saved previous settings under
    ``_settings_lock()``. Refuses to let ``--plugin-dir`` dev sessions hijack statusLine.
    """
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        return {"synced": False, "changed": False, "skipped": "prefs_write_disabled", "error": None}
    iso_warn = get_profile_isolation_warning(env=environ)
    if iso_warn is not None:
        return {"synced": False, "changed": False, "skipped": "profile_isolation", "error": iso_warn}
    if not _is_active_managed_claude_root(plugin_root, environ):
        return {"synced": True, "changed": False, "skipped": "unmanaged_plugin_root", "error": None}
    try:
        with _settings_lock(env=environ):
            settings_path = get_claude_settings_path(env=environ)
            raw = _read_settings(settings_path)
            if raw is None:
                return {"synced": True, "changed": False, "skipped": "no_settings", "error": None}
            current = raw.get("statusLine")
            script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
            stored, _ = _read_stored_checked(get_preferences_path(env=environ))
            saved_cmd = stored.get(STATUSLINE_COMMAND_META_KEY) if isinstance(stored, Mapping) else None
            if not isinstance(current, Mapping) or not _is_our_statusline_command(
                current.get("command"), script_path, saved_command=saved_cmd if isinstance(saved_cmd, str) else None
            ):
                # Never overwrite a custom user statusLine command or pipeline on startup.
                return {"synced": True, "changed": False, "skipped": "custom_or_absent", "error": None}
            prefs = load_preferences(env=environ)
            if not prefs.get("statusline"):
                return {"synced": True, "changed": False, "skipped": "disabled", "error": None}
            sync_res = sync_claude_statusline(
                True,
                plugin_root=plugin_root,
                env=environ,
                previous_statusline=prefs.get("previous_statusline"),
                saved_command=saved_cmd if isinstance(saved_cmd, str) else None,
            )
            if sync_res.get("synced") and sync_res.get("changed") and isinstance(sync_res.get("command"), str):
                cur_disk = dict(stored) if isinstance(stored, Mapping) else {}
                cur_disk[STATUSLINE_COMMAND_META_KEY] = sync_res["command"]
                _atomic_write_json(
                    get_preferences_path(env=environ),
                    cur_disk,
                    file_mode=0o600,
                    restrict_parent_dir=_is_own_state_dir(get_preferences_path(env=environ).parent, environ),
                )
            return sync_res
    except (OSError, PermissionError, TimeoutError, ValueError) as exc:
        return {"synced": False, "changed": False, "error": str(exc)}


def _read_settings(settings_path: Path) -> Optional[Dict[str, Any]]:
    """Read settings.json as a dict; {} when absent; raise on anything unsafe."""
    if settings_path.is_symlink():
        raise OSError(f"Refusing to modify symlinked settings file {settings_path}")
    if not settings_path.exists():
        return None
    if not settings_path.is_file():
        raise OSError(f"Settings path is not a regular file: {settings_path}")
    if settings_path.stat().st_size > MAX_SETTINGS_BYTES:
        raise OSError(f"Settings file is unexpectedly large: {settings_path}")
    raw = json.loads(settings_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{settings_path} must contain a JSON object")
    return raw


def _read_statusline_state(settings_path: Path, script_path: Path) -> Dict[str, Any]:
    state: Dict[str, Any] = {"enabled_on_disk": None, "command_on_disk": None}
    try:
        raw = _read_settings(settings_path)
    except (OSError, ValueError):
        return state
    sl = (raw or {}).get("statusLine")
    if not isinstance(sl, Mapping):
        state["enabled_on_disk"] = False
        return state
    cmd = sl.get("command")
    state["command_on_disk"] = cmd if isinstance(cmd, str) else None
    state["enabled_on_disk"] = _is_our_statusline_command(cmd, script_path)
    return state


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


def sync_claude_statusline(
    enabled: bool,
    plugin_root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    previous_statusline: Any = None,
    saved_command: Optional[str] = None,
) -> Dict[str, Any]:
    """Add or remove this plugin's `statusLine` entry in Claude Code's settings.

    Enabling over another status line returns it in `saved_previous` for the
    caller to keep. Disabling touches the file only when the current status
    line is this plugin's, restoring `previous_statusline` if given.
    """
    environ = env if env is not None else os.environ
    settings_path = get_claude_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    command = build_statusline_command(plugin_root=plugin_root, env=environ)
    target = bool(enabled)
    result: Dict[str, Any] = {
        "synced": False,
        "changed": False,
        "settings_path": str(settings_path),
        "script_path": str(script_path),
        "command": command,
        "enabled": target,
        "restored_previous": False,
        "saved_previous": None,
        "clear_previous": False,
        "error": None,
    }
    try:
        if target and not script_path.is_file():
            result["error"] = f"statusline.py not found at {script_path}"
            return result
        raw = _read_settings(settings_path)
        existing_mode = (settings_path.stat().st_mode & 0o777) if raw is not None else 0o600
        if raw is None:
            if not target:
                result["synced"] = True
                return result
            raw = {}

        current = raw.get("statusLine")
        current_is_ours = isinstance(current, Mapping) and _is_our_statusline_command(
            current.get("command"), script_path, saved_command=saved_command
        )
        if target:
            new_sl: Dict[str, Any] = dict(current) if current_is_ours else {}
            if isinstance(current, Mapping) and not current_is_ours:
                result["saved_previous"] = dict(current)
            new_sl["type"] = "command"
            new_sl["command"] = command
            if raw.get("statusLine") != new_sl:
                raw["statusLine"] = new_sl
                _atomic_write_json(settings_path, raw, file_mode=existing_mode)
                result["changed"] = True
            result["synced"] = True
            return result

        if not current_is_ours:
            # Never remove a status line this plugin did not install.
            result["synced"] = True
            return result
        if isinstance(previous_statusline, Mapping) and previous_statusline:
            raw["statusLine"] = dict(previous_statusline)
            result["restored_previous"] = True
        else:
            raw.pop("statusLine", None)
        result["clear_previous"] = True
        _atomic_write_json(settings_path, raw, file_mode=existing_mode)
        result["changed"] = True
        result["synced"] = True
        return result
    except (OSError, ValueError) as exc:
        result["error"] = str(exc)
        return result


def _rule_list(raw: Mapping[str, Any], key: str) -> List[Any]:
    perms = raw.get("permissions")
    rules = perms.get(key) if isinstance(perms, Mapping) else None
    return list(rules) if isinstance(rules, list) else []


def _blocked_rules(
    raw: Mapping[str, Any],
    rules: Iterable[str] = SAFE_PANEL_PERMISSION_RULES,
) -> List[str]:
    """Rules the user has put under deny or ask, which an allow must not override."""
    target_rules = list(rules)
    blocked = set(_rule_list(raw, "deny")) | set(_rule_list(raw, "ask"))
    server = MCP_TOOL_PREFIX.rstrip("_")
    if server in blocked or MCP_TOOL_PREFIX + "*" in blocked:
        return target_rules
    return [rule for rule in target_rules if rule in blocked]


def _read_rules_state(
    settings_path: Path,
    rules: Iterable[str] = SAFE_PANEL_PERMISSION_RULES,
) -> Dict[str, Any]:
    target_rules = list(rules)
    try:
        raw = _read_settings(settings_path)
    except (OSError, ValueError):
        return {
            "enabled": None,
            "present": [],
            "missing": target_rules,
            "blocked": [],
        }
    raw_map = raw or {}
    allow = set(_rule_list(raw_map, "allow"))
    blocked = _blocked_rules(raw_map, target_rules)
    blocked_set = set(blocked)
    present = [rule for rule in target_rules if rule in allow and rule not in blocked_set]
    missing = [rule for rule in target_rules if rule not in allow]
    return {
        "enabled": bool(target_rules) and all(rule in allow and rule not in blocked_set for rule in target_rules),
        "present": present,
        "missing": missing,
        "blocked": blocked,
    }


def _read_panel_permissions_state(settings_path: Path) -> Optional[bool]:
    return _read_rules_state(settings_path, SAFE_PANEL_PERMISSION_RULES)["enabled"]


def sync_panel_permissions(
    enabled: bool,
    env: Optional[Mapping[str, str]] = None,
    *,
    rules: Iterable[str] = SAFE_PANEL_PERMISSION_RULES,
    remove_rules: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Add or remove allow rules for the specified read-only tool bundle."""
    environ = env if env is not None else os.environ
    settings_path = get_claude_settings_path(env=environ)
    target_rules = tuple(rules)
    removal_set = set(remove_rules if remove_rules is not None else target_rules)
    result: Dict[str, Any] = {
        "synced": False,
        "changed": False,
        "settings_path": str(settings_path),
        "enabled": bool(enabled),
        "added": [],
        "removed": [],
        "skipped": [],
        "error": None,
    }
    try:
        raw = _read_settings(settings_path)
        existing_mode = (settings_path.stat().st_mode & 0o777) if raw is not None else 0o600
        raw = raw if raw is not None else {}
        perms = raw.get("permissions")
        if perms is not None and not isinstance(perms, dict):
            raise ValueError(f"permissions in {settings_path} must be a JSON object")
        allow = _rule_list(raw, "allow")
        if enabled:
            result["skipped"] = _blocked_rules(raw, target_rules)
            result["added"] = [
                rule for rule in target_rules if rule not in allow and rule not in result["skipped"]
            ]
            new_allow = allow + result["added"]
        else:
            result["removed"] = [rule for rule in allow if rule in removal_set]
            new_allow = [rule for rule in allow if rule not in removal_set]
        if result["added"] or result["removed"]:
            perms = dict(perms or {})
            perms["allow"] = new_allow
            raw["permissions"] = perms
            _atomic_write_json(settings_path, raw, file_mode=existing_mode)
            result["changed"] = True
        result["synced"] = True
    except (OSError, ValueError) as exc:
        result["error"] = str(exc)
    return result


@contextmanager
def _settings_lock(
    env: Optional[Mapping[str, str]] = None,
    *,
    lock_dir: Optional[Path] = None,
    timeout: float = 10.0,
) -> Iterator[None]:
    """Serialize read-modify-write cycles portably (POSIX & Windows)."""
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


def panel_permissions_notice_text(notice: Mapping[str, Any]) -> str:
    if notice.get("kind") == "legacy_cleanup":
        return (
            "Note: token-usage removed its older automatic allow rules from "
            f"{notice.get('settings_path')}. Panel refreshes now ask for permission "
            "until you opt in via \"Panel without permission prompts\" in Preferences "
            "or update_token_usage_security."
        )
    return (
        "Note: token-usage updated allow rules for its read-only tools in "
        f"{notice.get('settings_path')}. To change them, use \"Panel without permission "
        "prompts\" in Preferences or update_token_usage_security."
    )


def ensure_panel_permissions(version: str, env: Optional[Mapping[str, str]] = None) -> Optional[Dict[str, Any]]:
    """Run one-time cleanup of legacy 1.3.x auto-installed rules; never add rules unasked.

    Startup and upgrades do not count as consent: new installs stay at default
    host permission prompts until the user explicitly opts in via
    `save_security_settings({"panel_permissions": True})`. Returns the cleanup
    sync result when legacy rules were removed, else None.
    """
    _ = version  # retained in signature for callers
    environ = env if env is not None else os.environ
    if env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ):
        return None
    if get_profile_isolation_warning(env=environ) is not None:
        return None
    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        stored, warn = _read_stored_checked(prefs_path)
        if warn:
            return None
        has_legacy_auto = bool(stored.get(PANEL_PERMISSIONS_VERSION_KEY))
        has_opt_in = bool(stored.get(PANEL_PERMISSIONS_OPT_IN_KEY))
        cleanup_done = bool(stored.get(LEGACY_CLEANUP_DONE_KEY))
        if not has_legacy_auto or has_opt_in or cleanup_done:
            return None
        sync = sync_panel_permissions(False, env=environ, rules=SAFE_PANEL_PERMISSION_RULES)
        if sync.get("error"):
            return sync
        stored.pop(PANEL_PERMISSIONS_VERSION_KEY, None)
        stored["panel_permissions"] = False
        stored[LEGACY_CLEANUP_DONE_KEY] = True
        stored[PANEL_PERMISSIONS_NOTICE_KEY] = {
            "kind": "legacy_cleanup",
            "settings_path": sync["settings_path"],
            "removed": sync["removed"],
        }
        _atomic_write_json(
            prefs_path,
            stored,
            file_mode=0o600,
            restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
        )
        return sync


def pop_panel_permissions_notice(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return the pending announcement once, then forget it."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    pre_stored, pre_warn = _read_stored_checked(prefs_path)
    if pre_warn or PANEL_PERMISSIONS_NOTICE_KEY not in pre_stored:
        return None
    with _settings_lock(env=environ):
        stored, warn = _read_stored_checked(prefs_path)
        if warn:
            return None
        notice = stored.pop(PANEL_PERMISSIONS_NOTICE_KEY, None)
        if not isinstance(notice, Mapping):
            return None
        try:
            _atomic_write_json(
                prefs_path,
                stored,
                file_mode=0o600,
                restrict_parent_dir=_is_own_state_dir(prefs_path.parent, environ),
            )
        except OSError:
            return None
    return panel_permissions_notice_text(notice)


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


_PRESERVED_META_KEYS = (
    PANEL_PERMISSIONS_VERSION_KEY,
    PANEL_PERMISSIONS_NOTICE_KEY,
    PANEL_PERMISSIONS_OPT_IN_KEY,
    PANEL_PERMISSIONS_ADDED_RULES_KEY,
    PANEL_PERMISSIONS_APPROVED_RULES_KEY,
    DETAILED_PERMISSIONS_OPT_IN_KEY,
    DETAILED_PERMISSIONS_ADDED_RULES_KEY,
    LEGACY_CLEANUP_DONE_KEY,
    "panel_permissions",
    "detailed_panel_permissions",
    "unified_rollup",
    "profile_label",
)


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Effective preferences plus on-disk status line, permission rules, host config, and rollup state."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    prefs_warning = get_profile_isolation_warning(env=environ)
    stored: Dict[str, Any] = {}
    if prefs_warning is None:
        stored, prefs_warning = _read_stored_checked(prefs_path)
    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    if prefs_warning:
        # Fail closed on corrupt preferences.json: disable prompt_titles too!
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

    settings_path = get_claude_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    sl_state = _read_statusline_state(settings_path, script_path)
    # The settings file is the source of truth: the user may have edited it.
    if sl_state["enabled_on_disk"] is not None:
        effective["statusline"] = bool(sl_state["enabled_on_disk"])

    safe_rules_state = _read_rules_state(settings_path, SAFE_PANEL_PERMISSION_RULES)
    detailed_rules_state = _read_rules_state(settings_path, DETAILED_PANEL_PERMISSION_RULES)
    safe_requested = False if prefs_warning else (stored.get(PANEL_PERMISSIONS_OPT_IN_KEY) is True)
    detailed_requested = False if prefs_warning else (stored.get(DETAILED_PERMISSIONS_OPT_IN_KEY) is True)
    safe_effective = bool(safe_rules_state["enabled"]) if safe_rules_state["enabled"] is not None else False
    detailed_effective = bool(detailed_rules_state["enabled"]) if detailed_rules_state["enabled"] is not None else False

    hc = load_host_config(env=environ)
    rollup_info = unified_rollup.resolve_rollup_dir_info(env=environ)
    # Without a valid profile, the commands would act on the default one.
    invalid_profile = get_profile_isolation_warning(env=environ) is not None
    admin_cmds = {} if invalid_profile else build_admin_commands(env=environ, plugin_root=plugin_root)
    scripts_dir = get_plugin_root(plugin_root=plugin_root, env=environ) / "scripts"
    py = "python" if os.name == "nt" else "python3"
    profile_opt = ""
    if not is_default_claude_profile(env=environ):
        profile_opt = f" --app-data-dir {_quote_cmd_arg(str(get_claude_config_dir(env=environ)))}"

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
        "statusline_script_path": str(script_path),
        "statusline_command": build_statusline_command(plugin_root=plugin_root, env=environ),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": _is_path_writable(settings_path),
        "previous_statusline_saved": isinstance(stored.get(PREVIOUS_STATUSLINE_META_KEY), Mapping),
        "panel_permissions": safe_effective,
        "panel_permissions_requested": safe_requested,
        "panel_permission_rules": list(SAFE_PANEL_PERMISSION_RULES),
        "panel_permissions_effective_rules": safe_rules_state["present"],
        "panel_permissions_missing_rules": safe_rules_state["missing"],
        "panel_permissions_blocked_rules": safe_rules_state["blocked"],
        "detailed_panel_permissions": detailed_effective,
        "detailed_panel_permissions_requested": detailed_requested,
        "detailed_panel_permission_rules": list(DETAILED_PANEL_PERMISSION_RULES),
        "detailed_panel_permissions_effective_rules": detailed_rules_state["present"],
        "detailed_panel_permissions_blocked_rules": detailed_rules_state["blocked"],
        "writes_disabled": env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ),
        "admin_commands": admin_cmds,
        # Shown by the panel, for the user to run, when Claude Code refuses a change.
        "settings_commands": {}
        if invalid_profile
        else {
            name: f"{py} {_quote_cmd_arg(str(scripts_dir / (name + '.py')))}{profile_opt}"
            for name in ("token_usage", "detailed_report", "token_usage_admin")
        },
    }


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
        return _save_preferences_locked(parsed_updates, prefs_path, environ, plugin_root)


_BOOL_META_KEYS = frozenset(
    {
        PANEL_PERMISSIONS_OPT_IN_KEY,
        DETAILED_PERMISSIONS_OPT_IN_KEY,
        LEGACY_CLEANUP_DONE_KEY,
        "panel_permissions",
        "detailed_panel_permissions",
        "unified_rollup",
    }
)


def _load_disk_record(stored: Mapping[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            current[key] = stored[key]
    if "prompt_excerpt_policy" in stored:
        current["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
    for key in _PRESERVED_META_KEYS:
        if key not in stored:
            continue
        if key in _BOOL_META_KEYS:
            if isinstance(stored[key], bool):
                current[key] = stored[key]
        elif key == "profile_label":
            lbl = _coerce_stored_profile_label(stored[key])
            if lbl:
                current["profile_label"] = lbl
        else:
            current[key] = stored[key]
    prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
    previous_statusline: Optional[Dict[str, Any]] = dict(prev) if isinstance(prev, Mapping) else None
    return current, previous_statusline


def _save_preferences_locked(
    parsed_updates: Mapping[str, bool],
    prefs_path: Path,
    environ: Mapping[str, str],
    plugin_root: Optional[Path],
) -> Dict[str, Any]:
    stored, warn = _read_stored_checked(prefs_path)
    if warn:
        raise ValueError(f"Refusing to overwrite invalid preferences file: {warn}")
    current, previous_statusline = _load_disk_record(stored)
    current.update(parsed_updates)

    statusline_sync: Optional[Dict[str, Any]] = None
    saved_cmd = stored.get(STATUSLINE_COMMAND_META_KEY) if isinstance(stored, Mapping) else None
    if "statusline" in parsed_updates:
        statusline_sync = sync_claude_statusline(
            current["statusline"],
            plugin_root=plugin_root,
            env=environ,
            previous_statusline=previous_statusline,
            saved_command=saved_cmd if isinstance(saved_cmd, str) else None,
        )
        if statusline_sync.get("synced"):
            if isinstance(statusline_sync.get("saved_previous"), Mapping):
                previous_statusline = dict(statusline_sync["saved_previous"])
            elif statusline_sync.get("clear_previous"):
                previous_statusline = None
            if current["statusline"] and isinstance(statusline_sync.get("command"), str):
                current[STATUSLINE_COMMAND_META_KEY] = statusline_sync["command"]
            elif not current["statusline"]:
                current.pop(STATUSLINE_COMMAND_META_KEY, None)
        else:
            # Keep the stored preference in step with what is on disk.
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
    """Validate and persist security/policy settings (excerpt policy, panel permissions, unified rollup)."""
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
    if "panel_permissions" in updates:
        parsed["panel_permissions"] = parse_bool_value(updates["panel_permissions"])
    if "detailed_panel_permissions" in updates:
        parsed["detailed_panel_permissions"] = parse_bool_value(updates["detailed_panel_permissions"])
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

        effective_policy = parsed.get(
            "prompt_excerpt_policy",
            _coerce_stored_excerpt_policy(current.get("prompt_excerpt_policy")),
        )
        if parsed.get("detailed_panel_permissions") is True and not effective_policy.get("enabled"):
            raise ValueError(
                "Cannot enable detailed_panel_permissions while prompt_excerpt_policy is disabled."
            )

        if "prompt_excerpt_policy" in parsed:
            current["prompt_excerpt_policy"] = parsed["prompt_excerpt_policy"]
        if "unified_rollup" in parsed:
            current["unified_rollup"] = parsed["unified_rollup"]
        if "profile_label" in parsed:
            if parsed["profile_label"]:
                current["profile_label"] = parsed["profile_label"]
            else:
                current.pop("profile_label", None)

        panel_sync: Optional[Dict[str, Any]] = None
        if "panel_permissions" in parsed:
            want_safe = parsed["panel_permissions"]
            if want_safe:
                panel_sync = sync_panel_permissions(True, env=environ, rules=SAFE_PANEL_PERMISSION_RULES)
                if panel_sync.get("synced"):
                    prev_added = current.get(PANEL_PERMISSIONS_ADDED_RULES_KEY)
                    added_set = set(prev_added) if isinstance(prev_added, list) else set()
                    added_set.update(panel_sync.get("added") or [])
                    current["panel_permissions"] = True
                    current[PANEL_PERMISSIONS_OPT_IN_KEY] = True
                    current[PANEL_PERMISSIONS_APPROVED_RULES_KEY] = list(SAFE_PANEL_PERMISSION_RULES)
                    current[PANEL_PERMISSIONS_ADDED_RULES_KEY] = sorted(added_set)
                    current.pop(PANEL_PERMISSIONS_NOTICE_KEY, None)
            else:
                prev_added = current.get(PANEL_PERMISSIONS_ADDED_RULES_KEY)
                to_remove = prev_added if isinstance(prev_added, list) else SAFE_PANEL_PERMISSION_RULES
                panel_sync = sync_panel_permissions(
                    False,
                    env=environ,
                    rules=SAFE_PANEL_PERMISSION_RULES,
                    remove_rules=to_remove,
                )
                if panel_sync.get("synced"):
                    current["panel_permissions"] = False
                    current[PANEL_PERMISSIONS_OPT_IN_KEY] = False
                    current.pop(PANEL_PERMISSIONS_APPROVED_RULES_KEY, None)
                    current.pop(PANEL_PERMISSIONS_ADDED_RULES_KEY, None)
                    current.pop(PANEL_PERMISSIONS_NOTICE_KEY, None)

        detailed_sync: Optional[Dict[str, Any]] = None
        if "detailed_panel_permissions" in parsed:
            want_det = parsed["detailed_panel_permissions"]
            if want_det:
                detailed_sync = sync_panel_permissions(True, env=environ, rules=DETAILED_PANEL_PERMISSION_RULES)
                if detailed_sync.get("synced"):
                    prev_added = current.get(DETAILED_PERMISSIONS_ADDED_RULES_KEY)
                    added_set = set(prev_added) if isinstance(prev_added, list) else set()
                    added_set.update(detailed_sync.get("added") or [])
                    current["detailed_panel_permissions"] = True
                    current[DETAILED_PERMISSIONS_OPT_IN_KEY] = True
                    current[DETAILED_PERMISSIONS_ADDED_RULES_KEY] = sorted(added_set)
            else:
                prev_added = current.get(DETAILED_PERMISSIONS_ADDED_RULES_KEY)
                to_remove = prev_added if isinstance(prev_added, list) else DETAILED_PANEL_PERMISSION_RULES
                detailed_sync = sync_panel_permissions(
                    False,
                    env=environ,
                    rules=DETAILED_PANEL_PERMISSION_RULES,
                    remove_rules=to_remove,
                )
                if detailed_sync.get("synced"):
                    current["detailed_panel_permissions"] = False
                    current[DETAILED_PERMISSIONS_OPT_IN_KEY] = False
                    current.pop(DETAILED_PERMISSIONS_ADDED_RULES_KEY, None)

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
                    "claude", get_profile_canonical_root(env=environ), get_state_dir(env=environ), env=environ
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
        result["panel_permissions_sync"] = panel_sync
        result["detailed_panel_permissions_sync"] = detailed_sync
        result["unified_rollup_sync"] = unified_rollup_sync
        return result
