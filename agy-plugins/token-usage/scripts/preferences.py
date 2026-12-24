#!/usr/bin/env python3
"""Persistent user preferences and hooks.json sync for the token-usage plugin."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "show_sidebar_entrypoint": True,
    "precision_speed_hooks": False,
}

ALLOWED_PREF_KEYS = frozenset(DEFAULT_PREFERENCES.keys())
HOOK_NAME = "token-usage-speed"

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

    return {
        "show_sidebar_entrypoint": bool(effective["show_sidebar_entrypoint"]),
        "precision_speed_hooks": bool(effective["precision_speed_hooks"]),
        "prefs_path": str(prefs_path),
        "prefs_file_exists": file_exists,
        "hooks_path": str(hooks_path),
        "hooks_enabled_on_disk": hooks_enabled,
        "hooks_writable": _is_hooks_writable(hooks_path),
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

    current_disk: Dict[str, bool] = dict(DEFAULT_PREFERENCES)
    try:
        if prefs_path.is_file():
            parsed = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(parsed, Mapping):
                for key in ALLOWED_PREF_KEYS:
                    if key in parsed and isinstance(parsed[key], bool):
                        current_disk[key] = parsed[key]
    except (OSError, json.JSONDecodeError):
        pass

    for key, val in updates.items():
        current_disk[key] = parse_bool_value(val)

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
