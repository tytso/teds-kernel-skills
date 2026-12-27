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
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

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
SECURITY_SETTING_KEYS = frozenset({"prompt_excerpt_policy"})
LOCK_FILENAME = ".settings.lock"
PREVIOUS_STATUSLINE_META_KEY = "_previous_statusline"
PREFS_FILENAME = "preferences.json"
DEFAULT_PLUGIN_DATA_SUBPATH = Path(".codex") / "plugins" / "data" / "token-usage"
# The MCP server name in .mcp.json and the statusline tool it advertises.
STATUSLINE_SERVER = "token-usage-mcp"
STATUSLINE_TOOL = "token_usage_statusline"
_BARE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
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
    for key in ("TOKEN_USAGE_PLUGIN_ROOT", "PLUGIN_ROOT"):
        raw = environ.get(key)
        if isinstance(raw, str) and raw.strip() and "${" not in raw:
            return Path(raw.strip()).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def get_plugin_data_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    environ = env if env is not None else os.environ
    for key in ("TOKEN_USAGE_PLUGIN_DATA", "PLUGIN_DATA"):
        raw = environ.get(key)
        # An unexpanded "${PLUGIN_DATA}" means the host did not substitute it.
        if isinstance(raw, str) and raw.strip() and "${" not in raw:
            return Path(raw.strip()).expanduser()
    home = environ.get("CODEX_HOME")
    if isinstance(home, str) and home.strip():
        return Path(home.strip()).expanduser() / "plugins" / "data" / "token-usage"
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


def get_codex_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """The Codex config.toml the TUI reads `tui.status_line_provider` from."""
    environ = env if env is not None else os.environ
    explicit = environ.get("TOKEN_USAGE_CODEX_CONFIG_FILE")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit.strip()).expanduser()
    home = environ.get("CODEX_HOME")
    if isinstance(home, str) and home.strip():
        return Path(home.strip()).expanduser() / "config.toml"
    return _resolve_home_dir(env=environ) / ".codex" / "config.toml"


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


_TABLE_HEADER_RE = re.compile(r"^\s*\[")
_TUI_HEADER_RE = re.compile(r"^\s*\[\s*tui\s*\]\s*(?:#.*)?$")
_PROVIDER_KEY_RE = re.compile(r"^(?P<indent>\s*)status_line_provider\s*=\s*(?P<value>.*?)\s*$")
_DOTTED_PROVIDER_RE = re.compile(
    r"^\s*(?:tui\s*\.\s*status_line_provider\s*=|\[\s*tui\s*\.\s*status_line_provider\s*\])"
)


def _read_config_text(config_path: Path) -> Optional[str]:
    """Read config.toml; None when absent; raise on anything unsafe."""
    if config_path.is_symlink():
        raise OSError(f"Refusing to modify symlinked config file {config_path}")
    if not config_path.exists():
        return None
    if not config_path.is_file():
        raise OSError(f"Config path is not a regular file: {config_path}")
    if config_path.stat().st_size > MAX_SETTINGS_BYTES:
        raise OSError(f"Config file is unexpectedly large: {config_path}")
    return config_path.read_text(encoding="utf-8")


def _find_provider(lines: List[str]) -> Dict[str, Any]:
    """Locate the [tui] table and its status_line_provider line."""
    found: Dict[str, Any] = {"tui": None, "tui_end": None, "line": None, "value": None, "other_form": False}
    in_tui = False
    for idx, line in enumerate(lines):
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
    state["enabled_on_disk"] = _is_our_selection(found["value"])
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


def _atomic_write_text(path: Path, text: str, file_mode: int) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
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
                # Never remove a provider this plugin did not select.
                result["synced"] = True
                return result
            if isinstance(previous_statusline, str) and previous_statusline.strip():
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
def _settings_lock(env: Optional[Mapping[str, str]] = None) -> Iterator[None]:
    """Serialize preference and config.toml read-modify-write cycles."""
    if fcntl is None:
        yield
        return
    prefs_path = get_preferences_path(env=env)
    lock_path = prefs_path.parent / LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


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

    excerpt_policy = _coerce_stored_excerpt_policy(stored.get("prompt_excerpt_policy"))

    settings_path = get_codex_config_path(env=environ)
    sl_state = _read_statusline_state(settings_path)
    # config.toml is the source of truth: /statusline may have changed it.
    if sl_state["enabled_on_disk"] is not None:
        effective["statusline"] = bool(sl_state["enabled_on_disk"])

    return {
        "statusline": bool(effective["statusline"]),
        "prompt_titles": bool(effective["prompt_titles"]),
        "prompt_excerpt_policy": excerpt_policy,
        "prefs_path": str(prefs_path),
        "prefs_file_exists": prefs_path.is_file(),
        "statusline_settings_path": str(settings_path),
        "statusline_provider": build_statusline_selection(env=environ),
        "statusline_enabled_on_disk": sl_state["enabled_on_disk"],
        "statusline_command_on_disk": sl_state["command_on_disk"],
        "statusline_writable": _is_path_writable(settings_path),
        "previous_statusline_saved": isinstance(stored.get(PREVIOUS_STATUSLINE_META_KEY), str),
        "writes_disabled": env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=environ),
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
        stored = _read_stored(prefs_path)
        current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
        for key in ALLOWED_PREF_KEYS:
            if isinstance(stored.get(key), bool):
                current[key] = stored[key]
        if "prompt_excerpt_policy" in stored:
            current["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
        prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
        previous_statusline: Optional[str] = prev if isinstance(prev, str) else None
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
    """Validate and persist sensitive security/policy settings (e.g. prompt_excerpt_policy)."""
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

    prefs_path = get_preferences_path(env=environ)
    with _settings_lock(env=environ):
        stored = _read_stored(prefs_path)
        current: Dict[str, Any] = dict(DEFAULT_PREFERENCES)
        for key in ALLOWED_PREF_KEYS:
            if isinstance(stored.get(key), bool):
                current[key] = stored[key]
        if "prompt_excerpt_policy" in stored:
            current["prompt_excerpt_policy"] = _coerce_stored_excerpt_policy(stored["prompt_excerpt_policy"])
        prev = stored.get(PREVIOUS_STATUSLINE_META_KEY)
        if isinstance(prev, str):
            current[PREVIOUS_STATUSLINE_META_KEY] = prev
        current.update(parsed)
        _atomic_write_json(prefs_path, current, file_mode=0o600, restrict_parent_dir=True)

    return load_preferences(env=environ, plugin_root=plugin_root)
