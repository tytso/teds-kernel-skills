#!/usr/bin/env python3
"""Persistent preferences and status line setup for the token-usage plugin.

Claude Code plugins cannot install a status line themselves, so enabling it
means writing a `statusLine` entry to the user's Claude Code settings file.
This module does that on request only, keeps every other setting, and saves
any status line it replaces so that disabling restores it.
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "statusline": False,
}
ALLOWED_PREF_KEYS = frozenset(DEFAULT_PREFERENCES.keys())
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"
PREFS_FILENAME = "preferences.json"
DEFAULT_PLUGIN_DATA_SUBPATH = Path(".claude") / "plugins" / "data" / "token-usage-teds-token-usage"
MAX_SETTINGS_BYTES = 4 * 1024 * 1024

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n"})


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


def _read_stored(prefs_path: Path) -> Dict[str, Any]:
    try:
        if prefs_path.is_symlink() or not prefs_path.is_file():
            return {}
        parsed = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Effective preferences plus the on-disk status line state."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    stored = _read_stored(prefs_path)
    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            effective[key] = stored[key]

    settings_path = get_claude_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    sl_state = _read_statusline_state(settings_path, script_path)
    # The settings file is the source of truth: the user may have edited it.
    if sl_state["enabled_on_disk"] is not None:
        effective["statusline"] = bool(sl_state["enabled_on_disk"])

    return {
        "statusline": bool(effective["statusline"]),
        "prefs_path": str(prefs_path),
        "prefs_file_exists": prefs_path.is_file(),
        "statusline_settings_path": str(settings_path),
        "statusline_script_path": str(script_path),
        "statusline_command": build_statusline_command(plugin_root=plugin_root, env=environ),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": _is_path_writable(settings_path),
        "previous_statusline_saved": isinstance(stored.get(PREVIOUS_STATUSLINE_META_KEY), Mapping),
        "writes_disabled": env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ),
    }


def save_preferences(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, persist and apply preference updates."""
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
    stored = _read_stored(prefs_path)
    current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    for key in ALLOWED_PREF_KEYS:
        if isinstance(stored.get(key), bool):
            current[key] = stored[key]
    prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
    previous_statusline: Optional[Dict[str, Any]] = dict(prev) if isinstance(prev, Mapping) else None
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
