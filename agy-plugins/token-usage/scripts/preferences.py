#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Persistent user preferences and hooks.json sync for the token-usage plugin."""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "show_sidebar_entrypoint": True,
    "precision_speed_hooks": False,
    "agy_statusline": False,
}

ALLOWED_PREF_KEYS = frozenset(DEFAULT_PREFERENCES.keys())
HOOK_NAME = "token-usage-speed"
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n"})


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
    """Return $PLUGIN_DATA if set, else None."""
    environ = env if env is not None else os.environ
    raw = environ.get("PLUGIN_DATA")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return None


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


def get_preferences_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the persistent preferences.json path."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_PREFS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    plugin_data = get_plugin_data_dir(env=environ)
    if plugin_data is not None:
        return plugin_data / "preferences.json"
    home = _resolve_home_dir(env=environ)
    return home / ".gemini" / "config" / "token-usage-prefs.json"


def get_agy_settings_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the agy CLI settings.json path (~/.gemini/antigravity-cli/settings.json)."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_AGY_SETTINGS_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    home = _resolve_home_dir(env=environ)
    return home / ".gemini" / "antigravity-cli" / "settings.json"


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
    # Also recognize ~-expanded or differently-rooted token-usage/scripts/statusline.py
    norm_slashes = norm_cmd.replace("\\", "/")
    return "token-usage/scripts/statusline.py" in norm_slashes


def _read_statusline_state(
    settings_path: Path,
    script_path: Path,
) -> Dict[str, Any]:
    """Inspect ~/.gemini/antigravity-cli/settings.json for our statusLine state."""
    state: Dict[str, Any] = {
        "enabled_on_disk": None,
        "command_on_disk": None,
        "managed_by_plugin": False,
        "settings_exists": False,
    }
    try:
        if settings_path.is_symlink() or not settings_path.is_file():
            return state
        state["settings_exists"] = True
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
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
        # Walk up to nearest existing ancestor directory to check writability.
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
    """Enable or disable this plugin's statusLine entry in agy CLI settings.json.

    When enabling over a different existing statusLine entry, returns the prior
    entry in ``saved_previous`` so the caller can persist it and restore it on
    disable. When disabling, only modifies settings.json if the active
    statusLine belongs to this plugin.
    """
    environ = env if env is not None else os.environ
    settings_path = get_agy_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    command = build_statusline_command(plugin_root=plugin_root, env=environ)
    target = bool(enabled)

    result: Dict[str, Any] = {
        "synced": False,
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
        if settings_path.is_symlink():
            result["error"] = f"Refusing to modify symlinked settings.json at {settings_path}"
            return result
        if target and not script_path.is_file():
            result["error"] = f"statusline.py not found at {script_path}"
            return result

        existing_mode: Optional[int] = 0o600
        if settings_path.exists():
            if not settings_path.is_file():
                result["error"] = f"settings.json is not a regular file: {settings_path}"
                return result
            existing_mode = settings_path.stat().st_mode & 0o777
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

        # Disabling: never clobber an unrelated custom statusLine.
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
    except (OSError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
        return result


def get_telemetry_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve the directory for Tier 2 precision hook telemetry JSONL files."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_TELEMETRY_DIR")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    plugin_data = get_plugin_data_dir(env=environ)
    if plugin_data is not None:
        return plugin_data / "telemetry"
    home = _resolve_home_dir(env=environ)
    return home / ".gemini" / "config" / "token-usage-telemetry"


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
        if path.is_symlink():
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
    except (OSError, json.JSONDecodeError):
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
        "error": None,
    }
    try:
        if hooks_path.is_symlink():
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
    except (OSError, json.JSONDecodeError) as exc:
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


def load_preferences(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load effective preferences merged with disk state and environment overrides."""
    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)
    stored: Dict[str, Any] = {}
    file_exists = False
    try:
        if prefs_path.is_file():
            file_exists = True
            parsed = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(parsed, Mapping):
                for key in ALLOWED_PREF_KEYS:
                    if key in parsed and isinstance(parsed[key], bool):
                        stored[key] = parsed[key]
    except (OSError, json.JSONDecodeError):
        stored = {}

    effective: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    effective.update(stored)

    overrides = _read_env_overrides(env=environ)
    effective.update(overrides)

    root = get_plugin_root(plugin_root=plugin_root, env=environ)
    hooks_path = root / "hooks.json"
    hooks_enabled = _read_hooks_enabled(hooks_path)

    settings_path = get_agy_settings_path(env=environ)
    script_path = get_statusline_script_path(plugin_root=plugin_root, env=environ)
    sl_state = _read_statusline_state(settings_path, script_path)

    return {
        "show_sidebar_entrypoint": bool(effective["show_sidebar_entrypoint"]),
        "precision_speed_hooks": bool(effective["precision_speed_hooks"]),
        "agy_statusline": bool(effective["agy_statusline"]),
        "prefs_path": str(prefs_path),
        "prefs_file_exists": file_exists,
        "hooks_path": str(hooks_path),
        "hooks_enabled_on_disk": hooks_enabled,
        "hooks_writable": _is_hooks_writable(hooks_path),
        "statusline_settings_path": str(settings_path),
        "statusline_script_path": str(script_path),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": _is_path_writable(settings_path),
        "env_overrides": overrides,
    }


def save_preferences(
    updates: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, persist, and apply preference updates."""
    if not isinstance(updates, Mapping):
        raise ValueError("Preferences update must be a mapping.")

    unknown = sorted(set(updates.keys()) - ALLOWED_PREF_KEYS)
    if unknown:
        raise ValueError(
            f"Unknown preference key(s): {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(ALLOWED_PREF_KEYS))}"
        )

    environ = env if env is not None else os.environ
    prefs_path = get_preferences_path(env=environ)

    current_disk: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
    previous_statusline: Optional[Dict[str, Any]] = None
    try:
        if prefs_path.is_file():
            parsed = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(parsed, Mapping):
                for key in ALLOWED_PREF_KEYS:
                    if key in parsed and isinstance(parsed[key], bool):
                        current_disk[key] = parsed[key]
                prev = parsed.get(PREVIOUS_STATUSLINE_META_KEY)
                if isinstance(prev, Mapping):
                    previous_statusline = dict(prev)
    except (OSError, json.JSONDecodeError):
        pass

    for key, val in updates.items():
        current_disk[key] = parse_bool_value(val)

    statusline_sync: Optional[Dict[str, Any]] = None
    if "agy_statusline" in updates:
        statusline_sync = sync_agy_statusline(
            current_disk["agy_statusline"],
            plugin_root=plugin_root,
            env=environ,
            previous_statusline=previous_statusline,
        )
        if statusline_sync.get("synced"):
            if isinstance(statusline_sync.get("saved_previous"), Mapping):
                previous_statusline = dict(statusline_sync["saved_previous"])
            elif statusline_sync.get("clear_previous"):
                previous_statusline = None

    if previous_statusline is not None:
        current_disk[PREVIOUS_STATUSLINE_META_KEY] = previous_statusline

    _atomic_write_json(prefs_path, current_disk, file_mode=0o600, restrict_parent_dir=True)

    hooks_sync: Optional[Dict[str, Any]] = None
    if "precision_speed_hooks" in updates:
        hooks_sync = sync_hooks_json(
            current_disk["precision_speed_hooks"],
            plugin_root=plugin_root,
            env=environ,
        )

    result = load_preferences(env=environ, plugin_root=plugin_root)
    result["hooks_sync"] = hooks_sync
    result["statusline_sync"] = statusline_sync
    return result


def sync_preferences_on_startup(
    env: Optional[Mapping[str, str]] = None,
    plugin_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Re-apply saved precision_speed_hooks preference to hooks.json after upgrades."""
    prefs = load_preferences(env=env, plugin_root=plugin_root)
    if not prefs["prefs_file_exists"] and "precision_speed_hooks" not in prefs["env_overrides"]:
        return None
    desired = prefs["precision_speed_hooks"]
    on_disk = prefs["hooks_enabled_on_disk"]
    if on_disk is not None and on_disk != desired:
        return sync_hooks_json(desired, plugin_root=plugin_root, env=env)
    return None
