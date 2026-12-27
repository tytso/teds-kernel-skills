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
import shlex
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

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
    {"prompt_excerpt_policy", "panel_permissions", "detailed_panel_permissions"}
)
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"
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
DEFAULT_PLUGIN_DATA_SUBPATH = Path(".claude") / "plugins" / "data" / "token-usage-teds-token-usage"
MAX_SETTINGS_BYTES = 4 * 1024 * 1024

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n"})
_EXCERPT_POLICY_KEYS = frozenset(DEFAULT_PROMPT_EXCERPT_POLICY.keys())
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")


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


def get_plugin_data_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    environ = env if env is not None else os.environ
    raw = environ.get("CLAUDE_PLUGIN_DATA")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return _resolve_home_dir(env=environ) / DEFAULT_PLUGIN_DATA_SUBPATH


def get_reports_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the only directory --output may write to. It holds no plugin state."""
    return get_plugin_data_dir(env=env) / "reports"


def get_preferences_path(env: Optional[Mapping[str, str]] = None) -> Path:
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_PREFS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    return get_plugin_data_dir(env=environ) / PREFS_FILENAME


def get_claude_settings_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """The user settings file Claude Code reads the status line from."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_CLAUDE_SETTINGS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    config_dir = environ.get("CLAUDE_CONFIG_DIR")
    if isinstance(config_dir, str) and config_dir.strip():
        return Path(config_dir.strip()).expanduser() / "settings.json"
    return _resolve_home_dir(env=environ) / ".claude" / "settings.json"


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


def _is_our_statusline_command(command: Any, script_path: Path) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    norm_cmd = os.path.normcase(command.strip())
    if os.path.normcase(str(script_path)) in norm_cmd:
        return True
    return "token-usage/scripts/statusline.py" in norm_cmd.replace("\\", "/")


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
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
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
        if path.is_symlink():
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
            current.get("command"), script_path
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
def _settings_lock(env: Optional[Mapping[str, str]] = None) -> Iterator[None]:
    """Serialize read-modify-write cycles: Claude Code may start several servers at once."""
    if fcntl is None:
        yield
        return
    lock_path = get_plugin_data_dir(env=env) / LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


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
    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        stored = _read_stored(prefs_path)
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
        _atomic_write_json(prefs_path, stored, file_mode=0o600, restrict_parent_dir=True)
        return sync


def pop_panel_permissions_notice(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return the pending announcement once, then forget it."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    if PANEL_PERMISSIONS_NOTICE_KEY not in _read_stored(prefs_path):
        return None
    with _settings_lock(env=environ):
        stored = _read_stored(prefs_path)
        notice = stored.pop(PANEL_PERMISSIONS_NOTICE_KEY, None)
        if not isinstance(notice, Mapping):
            return None
        try:
            _atomic_write_json(prefs_path, stored, file_mode=0o600, restrict_parent_dir=True)
        except OSError:
            return None
    return panel_permissions_notice_text(notice)


def _read_stored(prefs_path: Path) -> Dict[str, Any]:
    try:
        if prefs_path.is_symlink() or not prefs_path.is_file():
            return {}
        parsed = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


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
)


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Effective preferences plus on-disk status line and permission rule states."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    stored = _read_stored(prefs_path)
    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            effective[key] = stored[key]

    excerpt_policy = _coerce_stored_excerpt_policy(stored.get("prompt_excerpt_policy"))

    settings_path = get_claude_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    sl_state = _read_statusline_state(settings_path, script_path)
    # The settings file is the source of truth: the user may have edited it.
    if sl_state["enabled_on_disk"] is not None:
        effective["statusline"] = bool(sl_state["enabled_on_disk"])

    safe_rules_state = _read_rules_state(settings_path, SAFE_PANEL_PERMISSION_RULES)
    detailed_rules_state = _read_rules_state(settings_path, DETAILED_PANEL_PERMISSION_RULES)
    safe_requested = bool(stored.get(PANEL_PERMISSIONS_OPT_IN_KEY, False))
    detailed_requested = bool(stored.get(DETAILED_PERMISSIONS_OPT_IN_KEY, False))
    safe_effective = bool(safe_rules_state["enabled"]) if safe_rules_state["enabled"] is not None else False
    detailed_effective = bool(detailed_rules_state["enabled"]) if detailed_rules_state["enabled"] is not None else False

    return {
        "statusline": bool(effective["statusline"]),
        "prompt_titles": bool(effective["prompt_titles"]),
        "prompt_excerpt_policy": excerpt_policy,
        "prefs_path": str(prefs_path),
        "prefs_file_exists": prefs_path.is_file(),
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
        # Shown by the panel, for the user to run, when Claude Code refuses a change.
        "settings_commands": {
            name: f"python3 {shlex.quote(str(Path(__file__).resolve().parent / (name + '.py')))}"
            for name in ("token_usage", "detailed_report")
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
    parsed_updates = {key: parse_bool_value(val) for key, val in updates.items()}

    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        return _save_preferences_locked(parsed_updates, prefs_path, environ, plugin_root)


def _load_disk_record(stored: Mapping[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            current[key] = stored[key]
    if "prompt_excerpt_policy" in stored:
        current["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
    for key in _PRESERVED_META_KEYS:
        if key in stored:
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
    stored = _read_stored(prefs_path)
    current, previous_statusline = _load_disk_record(stored)
    current.update(parsed_updates)

    statusline_sync: Optional[Dict[str, Any]] = None
    if "statusline" in parsed_updates:
        statusline_sync = sync_claude_statusline(
            current["statusline"],
            plugin_root=plugin_root,
            env=environ,
            previous_statusline=previous_statusline,
        )
        if statusline_sync.get("synced"):
            if isinstance(statusline_sync.get("saved_previous"), Mapping):
                previous_statusline = dict(statusline_sync["saved_previous"])
            elif statusline_sync.get("clear_previous"):
                previous_statusline = None
        else:
            # Keep the stored preference in step with what is on disk.
            current["statusline"] = not current["statusline"]

    if previous_statusline is not None:
        current[PREVIOUS_STATUSLINE_META_KEY] = previous_statusline
    _atomic_write_json(prefs_path, current, file_mode=0o600, restrict_parent_dir=True)

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["statusline_sync"] = statusline_sync
    return result


def save_security_settings(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate and persist security/policy settings (excerpt policy & panel permissions)."""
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

    parsed: Dict[str, Any] = {}
    if "prompt_excerpt_policy" in updates:
        parsed["prompt_excerpt_policy"] = validate_prompt_excerpt_policy(updates["prompt_excerpt_policy"])
    if "panel_permissions" in updates:
        parsed["panel_permissions"] = parse_bool_value(updates["panel_permissions"])
    if "detailed_panel_permissions" in updates:
        parsed["detailed_panel_permissions"] = parse_bool_value(updates["detailed_panel_permissions"])

    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        stored = _read_stored(prefs_path)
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
        _atomic_write_json(prefs_path, current, file_mode=0o600, restrict_parent_dir=True)

        result = load_preferences(env=environ, plugin_root=plugin_root)
        result["panel_permissions_sync"] = panel_sync
        result["detailed_panel_permissions_sync"] = detailed_sync
        return result
