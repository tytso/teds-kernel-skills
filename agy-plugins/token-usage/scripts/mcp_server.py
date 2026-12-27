#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Zero-dependency stdio MCP server exposing Antigravity conversation token usage,
historical cross-session leaderboards, generation speed telemetry, and preferences.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import history_index  # noqa: E402
import preferences  # noqa: E402
import self_update  # noqa: E402
import token_usage  # noqa: E402

SERVER_NAME = "token-usage"
SERVER_VERSION = "1.4.5"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
TOOL_NAME = "get_conversation_token_usage"
LEADERBOARD_TOOL_NAME = "get_token_usage_leaderboard"
GET_PREFS_TOOL_NAME = "get_token_usage_preferences"
UPDATE_PREFS_TOOL_NAME = "update_token_usage_preferences"
CHECK_UPDATE_TOOL_NAME = "check_token_usage_plugin_update"
SELF_UPDATE_TOOL_NAME = "update_token_usage_plugin"
SELF_UPDATE_HOST = "agy"
APP_URI = "ui://token-usage/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
DEFAULT_APP_HTML_PATH = Path(SCRIPT_DIR).resolve().parent / "ui" / "app.html"
QUOTA_CACHE_TTL_SECONDS = 30.0

_quota_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def clear_quota_cache() -> None:
    """Clear the in-memory quota cache (useful in tests)."""
    _quota_cache.clear()


def _get_quota_cached(
    force_refresh: bool = False,
    agy_bin: Optional[str] = None,
) -> Dict[str, Any]:
    cache_key = agy_bin or os.environ.get("AGY_BIN") or "__default__"
    now_mono = time.monotonic()
    if not force_refresh:
        cached = _quota_cache.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < QUOTA_CACHE_TTL_SECONDS:
            return cached[1]
    fresh = token_usage.fetch_quota_usage(agy_bin=agy_bin)
    _quota_cache[cache_key] = (now_mono, fresh)
    return fresh


def _read_app_html() -> str:
    override = os.environ.get("TOKEN_USAGE_APP_HTML")
    html_path = Path(override).expanduser() if override else DEFAULT_APP_HTML_PATH
    return html_path.read_text(encoding="utf-8")


TOOL_DEFINITION: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Return the total number of tokens consumed (uncached input, cache read, "
        "optional cache write, output, grand total, cache hit rate, current context "
        "window size, and current model maximum context capacity), generation speed "
        "telemetry (effective tok/s across steps and models), estimated API-equivalent "
        "USD cost (with cache savings and unpriced call tracking), every model used by "
        "the current Antigravity conversation (optionally including spawned subagents), "
        "and the remaining 5-hour and weekly rolling quota from `agy usage --json`. "
        "Pass conversation_id and app_data_dir from <user_information> (or transcript_path) "
        "for exact scoping. In the Antigravity App, this tool also opens/updates the "
        "interactive Token Usage side panel."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "conversation_id": {
                "type": "string",
                "description": (
                    "UUID of the Antigravity conversation to inspect "
                    "(recommended: pass the current conversation ID from <user_information>)."
                ),
            },
            "transcript_path": {
                "type": "string",
                "description": "Explicit path to a conversation transcript.jsonl file.",
            },
            "app_data_dir": {
                "type": "string",
                "description": (
                    "Optional override for the Antigravity app data directory "
                    "(e.g. ~/.gemini/antigravity-cli)."
                ),
            },
            "include_subagents": {
                "type": "boolean",
                "description": "Include spawned subagent conversations in totals (default: true).",
                "default": True,
            },
            "include_quota": {
                "type": "boolean",
                "description": (
                    "Fetch 5-hour and weekly rolling quota remaining via `agy usage --json` "
                    "(default: true; cached for 30s)."
                ),
                "default": True,
            },
            "force_refresh_quota": {
                "type": "boolean",
                "description": "Bypass the 30s quota cache and re-query `agy usage --json` (default: false).",
                "default": False,
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "artifact", "json", "text"],
                "description": (
                    "Text presentation format for the tool result (default: markdown). "
                    "Use 'artifact' for a rich dashboard suitable for the Antigravity Artifacts side panel."
                ),
                "default": "markdown",
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "Token Usage"}
            ]
        },
    },
}


def _build_leaderboard_tool_definition(show_sidebar_entrypoint: bool) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "ui": {"resourceUri": APP_URI},
    }
    if show_sidebar_entrypoint:
        meta["com.google.antigravity/ui"] = {
            "entrypoints": [
                {"type": "global", "title": "Token Usage"}
            ]
        }
    return {
        "name": LEADERBOARD_TOOL_NAME,
        "description": (
            "Rank past Antigravity conversations across a time window ('all', '30d', "
            "'7d', '24h', '5h', 'weekly', or positive hours) by total tokens, estimated "
            "USD cost, output tokens, model calls, cache savings, or recency. Returns "
            "historical KPIs (total tokens, cost, active days, streak, peak day, daily "
            "activity series for heatmap) and the Top-N heaviest sessions using an "
            "incremental local SQLite index cache."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {
                    "type": "string",
                    "description": (
                        "Time window: 'all' (default), '<N>d' (e.g. '7d', '30d', '90d'), "
                        "'5h', 'weekly', or positive hours (e.g. '24h')."
                    ),
                    "default": "all",
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["tokens", "cost", "output", "calls", "cache_savings", "recent"],
                    "description": "Metric to rank sessions by (default: tokens).",
                    "default": "tokens",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": history_index.MAX_LEADERBOARD_LIMIT,
                    "description": "Number of top sessions to return (1-100, default: 10).",
                    "default": history_index.DEFAULT_LEADERBOARD_LIMIT,
                },
                "app_data_dir": {
                    "type": "string",
                    "description": "Optional override for the Antigravity app data directory.",
                },
                "include_subagents": {
                    "type": "boolean",
                    "description": "Roll spawned subagents into their parent session (default: true).",
                    "default": True,
                },
                "include_quota": {
                    "type": "boolean",
                    "description": "Include 5-hour/weekly quota summary (default: false).",
                    "default": False,
                },
                "force_refresh_quota": {
                    "type": "boolean",
                    "description": "Bypass the 30s quota cache when include_quota is true.",
                    "default": False,
                },
                "use_cache": {
                    "type": "boolean",
                    "description": "Use incremental SQLite history index cache (default: true).",
                    "default": True,
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "artifact", "json", "text"],
                    "description": "Text presentation format for the tool result (default: markdown).",
                    "default": "markdown",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "_meta": meta,
    }


GET_PREFS_TOOL_DEFINITION: Dict[str, Any] = {
    "name": GET_PREFS_TOOL_NAME,
    "description": (
        "Return current token-usage plugin preferences, hooks.json status, "
        "and agy CLI statusLine status in ~/.gemini/antigravity-cli/settings.json."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {
        "ui": {"visibility": ["model", "app"]},
    },
}

UPDATE_PREFS_TOOL_DEFINITION: Dict[str, Any] = {
    "name": UPDATE_PREFS_TOOL_NAME,
    "description": (
        "Update persistent token-usage plugin preferences (show_sidebar_entrypoint, "
        "precision_speed_hooks, agy_statusline), sync hooks.json, and enable/disable "
        "the agy TUI live statusLine in ~/.gemini/antigravity-cli/settings.json."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "show_sidebar_entrypoint": {
                "type": "boolean",
                "description": (
                    "Show or hide the full-page Token Usage Leaderboard icon in the left "
                    "sidebar (hide to save space on mobile PWA screens)."
                ),
            },
            "precision_speed_hooks": {
                "type": "boolean",
                "description": (
                    "Enable or disable PreInvocation/Stop hooks in hooks.json for "
                    "millisecond speed telemetry, final-turn coverage, and in-flight timer."
                ),
            },
            "agy_statusline": {
                "type": "boolean",
                "description": (
                    "Enable or disable the token-usage live status line in "
                    "~/.gemini/antigravity-cli/settings.json (disabling restores any "
                    "previously configured statusLine)."
                ),
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {
        "ui": {"visibility": ["model", "app"]},
    },
}


CHECK_UPDATE_TOOL_DEFINITION: Dict[str, Any] = {
    "name": CHECK_UPDATE_TOOL_NAME,
    "description": (
        "Check GitHub (tytso/agy-token-usage) for a newer version of the token-usage "
        "plugin. Returns the installed and latest versions, whether an update is "
        "available, whether this copy can be updated automatically, and the status "
        "of the most recent update run. Results are cached for 15 minutes unless "
        "force is true."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "force": {
                "type": "boolean",
                "description": "Bypass the 15-minute cache and query GitHub again (default: false).",
                "default": False,
            },
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
    "_meta": {
        "ui": {"visibility": ["model", "app"]},
    },
}

SELF_UPDATE_TOOL_DEFINITION: Dict[str, Any] = {
    "name": SELF_UPDATE_TOOL_NAME,
    "description": (
        "Update the installed token-usage plugin to the latest version published on "
        "GitHub (tytso/agy-token-usage). Downloads and validates the new version, "
        "then reinstalls the plugin with `agy plugin uninstall` / `agy plugin install` "
        "in a background process, restoring the old version if the install fails. "
        "Only call this when the user asks to update the plugin. Poll "
        "check_token_usage_plugin_update for progress; the MCP server must be "
        "restarted afterwards to load the new version."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "_meta": {
        "ui": {"visibility": ["model", "app"]},
    },
}


def _env_flag(name: str) -> bool:
    raw = os.environ.get(name)
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return preferences.parse_bool_value(raw)
    except ValueError:
        return False


def _build_tools_list() -> List[Dict[str, Any]]:
    prefs = preferences.load_preferences()
    tools: List[Dict[str, Any]] = [TOOL_DEFINITION]
    if not _env_flag("TOKEN_USAGE_DISABLE_LEADERBOARD"):
        tools.append(
            _build_leaderboard_tool_definition(
                show_sidebar_entrypoint=bool(prefs.get("show_sidebar_entrypoint", True))
            )
        )
    tools.append(GET_PREFS_TOOL_DEFINITION)
    if not _env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE"):
        tools.append(UPDATE_PREFS_TOOL_DEFINITION)
    tools.append(CHECK_UPDATE_TOOL_DEFINITION)
    if not self_update.self_update_disabled():
        tools.append(SELF_UPDATE_TOOL_DEFINITION)
    return tools


def _jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_error(message: str) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": f"Error: {message}"}],
        "isError": True,
    }


def _validate_mcp_app_data_dir(raw_dir: str) -> str:
    if not raw_dir or "\x00" in raw_dir:
        raise ValueError("app_data_dir must be a non-empty path without NUL bytes.")
    candidate = Path(raw_dir).expanduser()
    if not token_usage.is_allowed_app_data_dir(candidate):
        raise ValueError(
            "app_data_dir is not a recognized Antigravity app data directory. "
            "Set ANTIGRAVITY_APP_DATA_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
            "in the MCP server environment to allow a custom directory."
        )
    return str(candidate.resolve())


def _validate_mcp_transcript_path(
    raw_path: str,
    validated_app_dir: Optional[str] = None,
) -> str:
    if not raw_path or "\x00" in raw_path:
        raise ValueError("transcript_path must be a non-empty path without NUL bytes.")
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError:
        raise ValueError("transcript_path is not a permitted Antigravity transcript path.")

    if resolved.name not in ("transcript.jsonl", "transcript_full.jsonl"):
        raise ValueError(
            "transcript_path must point to a transcript.jsonl or transcript_full.jsonl file "
            "inside an allowed Antigravity brain directory."
        )

    cid, brain_dir = token_usage._derive_conversation_id_and_brain(resolved)
    if cid is None or brain_dir is None or brain_dir.name != "brain":
        raise ValueError(
            "transcript_path must follow the Antigravity layout "
            "<app_data_dir>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl."
        )

    token_usage._validate_conversation_id(cid)
    brain_resolved = brain_dir.resolve()
    if not resolved.is_relative_to(brain_resolved):
        raise ValueError("transcript_path escapes its brain directory.")

    app_root = brain_resolved.parent
    if not token_usage.is_allowed_app_data_dir(app_root):
        raise ValueError(
            "transcript_path must be located under a recognized Antigravity app data directory. "
            "Set ANTIGRAVITY_APP_DATA_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
            "in the MCP server environment to allow a custom directory."
        )
    if validated_app_dir is not None:
        if os.path.normcase(str(app_root)) != os.path.normcase(str(Path(validated_app_dir).resolve())):
            raise ValueError("transcript_path does not reside inside the specified app_data_dir.")
    return str(resolved)


def _handle_conversation_tool(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    allowed_keys = {
        "conversation_id",
        "transcript_path",
        "app_data_dir",
        "include_subagents",
        "include_quota",
        "force_refresh_quota",
        "format",
    }
    unknown = sorted(set(arguments.keys()) - allowed_keys)
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")

    conv_id = arguments.get("conversation_id")
    tx_path = arguments.get("transcript_path")
    app_data_dir = arguments.get("app_data_dir")
    include_subagents = arguments.get("include_subagents", True)
    include_quota = arguments.get("include_quota", True)
    force_refresh_quota = arguments.get("force_refresh_quota", False)
    fmt = arguments.get("format", "markdown")

    if conv_id is not None and not isinstance(conv_id, str):
        return _tool_error("conversation_id must be a string.")
    if tx_path is not None and not isinstance(tx_path, str):
        return _tool_error("transcript_path must be a string.")
    if app_data_dir is not None and not isinstance(app_data_dir, str):
        return _tool_error("app_data_dir must be a string.")
    if not isinstance(include_subagents, bool):
        return _tool_error("include_subagents must be a boolean.")
    if not isinstance(include_quota, bool):
        return _tool_error("include_quota must be a boolean.")
    if not isinstance(force_refresh_quota, bool):
        return _tool_error("force_refresh_quota must be a boolean.")
    if fmt not in ("markdown", "artifact", "json", "text"):
        return _tool_error("format must be one of: markdown, artifact, json, text.")

    if _env_flag("TOKEN_USAGE_CURRENT_SESSION_ONLY"):
        pinned_cid = (os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
        if not pinned_cid:
            return _tool_error(
                "Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY "
                "and ANTIGRAVITY_CONVERSATION_ID is not set."
            )
        if tx_path:
            return _tool_error(
                "Explicit transcript_path is disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY."
            )
        if conv_id and conv_id.strip().lower() != pinned_cid.lower():
            return _tool_error(
                "Cross-session conversation_id queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY."
            )
        conv_id = pinned_cid

    validated_app_dir: Optional[str] = None
    validated_tx_path: Optional[str] = None
    try:
        if app_data_dir:
            validated_app_dir = _validate_mcp_app_data_dir(app_data_dir)
        if tx_path:
            validated_tx_path = _validate_mcp_transcript_path(
                tx_path, validated_app_dir=validated_app_dir
            )
    except ValueError as exc:
        return _tool_error(str(exc))

    quota_data = _get_quota_cached(force_refresh=force_refresh_quota) if include_quota else None

    try:
        report = token_usage.analyze_conversation(
            transcript_path=validated_tx_path,
            conversation_id=conv_id or None,
            app_data_dir=validated_app_dir,
            include_subagents=include_subagents,
            include_quota=False,
            quota_data=quota_data,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _tool_error(str(exc))

    if fmt == "artifact":
        rendered = token_usage.format_artifact(report)
    elif fmt == "json":
        rendered = token_usage.format_json(report)
    elif fmt == "text":
        rendered = token_usage.format_text(report)
    else:
        rendered = token_usage.format_markdown(report)

    return {
        "content": [{"type": "text", "text": rendered}],
        "structuredContent": report,
        "isError": False,
    }


def _handle_leaderboard_tool(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    if _env_flag("TOKEN_USAGE_DISABLE_LEADERBOARD"):
        return _tool_error("Leaderboard tool is disabled by TOKEN_USAGE_DISABLE_LEADERBOARD.")
    allowed_keys = {
        "window",
        "sort_by",
        "limit",
        "app_data_dir",
        "include_subagents",
        "include_quota",
        "force_refresh_quota",
        "use_cache",
        "format",
    }
    unknown = sorted(set(arguments.keys()) - allowed_keys)
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")

    window = arguments.get("window", "all")
    sort_by = arguments.get("sort_by", "tokens")
    limit = arguments.get("limit", history_index.DEFAULT_LEADERBOARD_LIMIT)
    app_data_dir = arguments.get("app_data_dir")
    include_subagents = arguments.get("include_subagents", True)
    include_quota = arguments.get("include_quota", False)
    force_refresh_quota = arguments.get("force_refresh_quota", False)
    use_cache = arguments.get("use_cache", True)
    fmt = arguments.get("format", "markdown")

    if window is not None and not isinstance(window, str):
        return _tool_error("window must be a string.")
    if not isinstance(sort_by, str):
        return _tool_error("sort_by must be a string.")
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _tool_error("limit must be an integer.")
    if app_data_dir is not None and not isinstance(app_data_dir, str):
        return _tool_error("app_data_dir must be a string.")
    if not isinstance(include_subagents, bool):
        return _tool_error("include_subagents must be a boolean.")
    if not isinstance(include_quota, bool):
        return _tool_error("include_quota must be a boolean.")
    if not isinstance(force_refresh_quota, bool):
        return _tool_error("force_refresh_quota must be a boolean.")
    if not isinstance(use_cache, bool):
        return _tool_error("use_cache must be a boolean.")
    if fmt not in ("markdown", "artifact", "json", "text"):
        return _tool_error("format must be one of: markdown, artifact, json, text.")

    validated_app_dir: Optional[str] = None
    if app_data_dir:
        try:
            validated_app_dir = _validate_mcp_app_data_dir(app_data_dir)
        except ValueError as exc:
            return _tool_error(str(exc))

    quota_data = _get_quota_cached(force_refresh=force_refresh_quota) if include_quota else None

    try:
        report = token_usage.analyze_leaderboard(
            window_spec=window or "all",
            sort_by=sort_by,
            limit=limit,
            app_data_dir=validated_app_dir,
            include_subagents=include_subagents,
            include_quota=False,
            quota_data=quota_data,
            use_cache=use_cache,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        return _tool_error(str(exc))

    if fmt == "artifact":
        rendered = token_usage.format_leaderboard_artifact(report)
    elif fmt == "json":
        rendered = token_usage.format_leaderboard_json(report)
    elif fmt == "text":
        rendered = token_usage.format_leaderboard_text(report)
    else:
        rendered = token_usage.format_leaderboard_markdown(report)

    return {
        "content": [{"type": "text", "text": rendered}],
        "structuredContent": report,
        "isError": False,
    }


def _handle_get_prefs_tool(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    if arguments:
        unknown = sorted(arguments.keys())
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")
    prefs = preferences.load_preferences()
    return {
        "content": [{"type": "text", "text": json.dumps(prefs, indent=2)}],
        "structuredContent": prefs,
        "isError": False,
    }


def _handle_update_prefs_tool(
    arguments: Mapping[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if _env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE"):
        return _tool_error("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE."), []
    allowed_keys = set(preferences.ALLOWED_PREF_KEYS)
    unknown = sorted(set(arguments.keys()) - allowed_keys)
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}"), []

    before = preferences.load_preferences()
    updates: Dict[str, bool] = {}
    for key in allowed_keys:
        if key in arguments:
            val = arguments[key]
            if not isinstance(val, bool):
                return _tool_error(f"{key} must be a boolean."), []
            updates[key] = val

    if not updates:
        return {
            "content": [{"type": "text", "text": json.dumps(before, indent=2)}],
            "structuredContent": before,
            "isError": False,
        }, []

    try:
        updated = preferences.save_preferences(updates)
    except (ValueError, OSError) as exc:
        return _tool_error(str(exc)), []

    notifications: List[Dict[str, Any]] = []
    sidebar_changed = before.get("show_sidebar_entrypoint") != updated.get("show_sidebar_entrypoint")
    updated["sidebar_changed"] = sidebar_changed
    if sidebar_changed:
        notifications.append(
            {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        )

    return {
        "content": [{"type": "text", "text": json.dumps(updated, indent=2)}],
        "structuredContent": updated,
        "isError": False,
    }, notifications


def _plugin_root() -> Path:
    return preferences.get_plugin_root()


def _handle_check_update_tool(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    unknown = sorted(set(arguments.keys()) - {"force"})
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")
    force = arguments.get("force", False)
    if not isinstance(force, bool):
        return _tool_error("force must be a boolean.")
    report = self_update.check_for_update(
        SELF_UPDATE_HOST, _plugin_root(), force=force, running_version=SERVER_VERSION
    )
    installed = report.get("installed_version") or "unknown"
    latest = report.get("latest_version") or "unknown"
    if report.get("check_error"):
        summary = f"Installed token-usage {installed}; could not check GitHub: {report['check_error']}"
    elif report.get("update_available"):
        summary = f"token-usage {latest} is available (installed: {installed})."
        if not report.get("can_update"):
            summary += f" Automatic update unavailable: {report.get('cannot_update_reason')}"
    elif report.get("restart_required") and report.get("running_version") and report.get("running_version") != installed:
        summary = (
            f"token-usage {installed} is installed on disk, but the MCP server is still "
            f"running {report['running_version']}. Restart token-usage_token-usage-mcp (or Antigravity) to load it."
        )
    else:
        summary = f"token-usage {installed} is up to date (latest published: {latest})."
    if report.get("source_overridden"):
        summary += (
            f"\nUpdates come from github.com/{report.get('repo')} ({report.get('ref')}), set by "
            "TOKEN_USAGE_UPDATE_REPO or TOKEN_USAGE_UPDATE_REF instead of the plugin's default source."
        )
    last = report.get("last_update")
    if isinstance(last, dict) and last.get("message"):
        summary += f"\nLast update ({last.get('state')}): {last.get('message')}"
    return {
        "content": [{"type": "text", "text": summary}],
        "structuredContent": report,
        "isError": False,
    }


def _handle_self_update_tool(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    if arguments:
        return _tool_error(f"Unknown argument(s): {', '.join(sorted(arguments.keys()))}")
    if self_update.self_update_disabled():
        return _tool_error("Self-update is disabled by TOKEN_USAGE_DISABLE_SELF_UPDATE.")
    try:
        result = self_update.start_update(SELF_UPDATE_HOST, _plugin_root())
    except OSError as exc:
        return _tool_error(f"Could not start the update: {exc}")
    if not result.get("started"):
        return {
            "content": [{"type": "text", "text": f"Update not started: {result.get('error')}"}],
            "structuredContent": result,
            "isError": True,
        }
    return {
        "content": [
            {
                "type": "text",
                "text": (
                    f"{result.get('message')} Progress: check_token_usage_plugin_update; "
                    f"log: {result.get('log')}"
                ),
            }
        ],
        "structuredContent": result,
        "isError": False,
    }


def _handle_tool_call(
    params: Mapping[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        return _tool_error("Tool arguments must be a JSON object."), []

    if name == TOOL_NAME:
        return _handle_conversation_tool(arguments), []
    if name == LEADERBOARD_TOOL_NAME:
        return _handle_leaderboard_tool(arguments), []
    if name == GET_PREFS_TOOL_NAME:
        return _handle_get_prefs_tool(arguments), []
    if name == UPDATE_PREFS_TOOL_NAME:
        return _handle_update_prefs_tool(arguments)
    if name == CHECK_UPDATE_TOOL_NAME:
        return _handle_check_update_tool(arguments), []
    if name == SELF_UPDATE_TOOL_NAME:
        return _handle_self_update_tool(arguments), []
    return _tool_error(f"Unknown tool: {name!r}"), []


def handle_message_with_notifications(
    msg: Any,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Process a single JSON-RPC 2.0 message, returning (response, notifications)."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object"), []

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")

    # Notifications carry no id and must not receive a response.
    if not has_id:
        return None, []

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method string"), []

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object"), []

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        protocol_version = (
            requested_version
            if isinstance(requested_version, str) and requested_version.strip()
            else DEFAULT_PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        ), []

    if method == "ping":
        return _jsonrpc_result(req_id, {}), []

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": _build_tools_list()}), []

    if method == "tools/call":
        result, notifications = _handle_tool_call(params)
        return _jsonrpc_result(req_id, result), notifications

    if method == "resources/list":
        return _jsonrpc_result(
            req_id,
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Token Usage Panel",
                        "description": (
                            "Interactive dashboard showing conversation token usage, "
                            "generation speed telemetry, estimated API-equivalent USD "
                            "cost, historical cross-session leaderboards, and rolling quota."
                        ),
                        "mimeType": APP_MIME_TYPE,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        ), []

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri!r}"), []
        try:
            html_text = _read_app_html()
        except OSError as exc:
            return _jsonrpc_error(req_id, -32603, f"Failed to read UI resource: {exc}"), []
        return _jsonrpc_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME_TYPE,
                        "text": html_text,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        ), []

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": []}), []

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}"), []


def handle_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Process a single JSON-RPC 2.0 message and return a response dict or None."""
    response, _ = handle_message_with_notifications(msg)
    return response


def _write_message(response: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        preferences.sync_preferences_on_startup()
    except Exception:
        pass

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_message(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            response, notifications = handle_message_with_notifications(msg)
        except Exception as exc:  # pragma: no cover - defensive loop guard
            print(f"[token-usage mcp] internal error: {exc}", file=sys.stderr)
            req_id = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and "id" in msg:
                _write_message(_jsonrpc_error(req_id, -32603, f"Internal error: {exc}"))
            continue
        if response is not None:
            _write_message(response)
        for notif in notifications:
            _write_message(notif)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
