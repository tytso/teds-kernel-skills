#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Zero-dependency stdio MCP server exposing Claude Code conversation token usage."""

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
SERVER_VERSION = "1.3.7"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
TOOL_NAME = "get_conversation_token_usage"
LEADERBOARD_TOOL_NAME = "get_token_usage_leaderboard"
GET_PREFS_TOOL_NAME = "get_token_usage_preferences"
UPDATE_PREFS_TOOL_NAME = "update_token_usage_preferences"
CHECK_UPDATE_TOOL_NAME = "check_token_usage_plugin_update"
SELF_UPDATE_TOOL_NAME = "update_token_usage_plugin"
SELF_UPDATE_HOST = "claude"
# The Claude desktop app caches a panel by its URI and does not read it again
# when the server restarts, so a new version needs a new URI.
APP_URI = f"ui://token-usage/app-{SERVER_VERSION}.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
UI_EXTENSION = "io.modelcontextprotocol/ui"
CLIENT_CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
REPORT_META = "token-usage/report"
PREFS_META = "token-usage/preferences"
QUOTA_CACHE_TTL_SECONDS = 30.0

_quota_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_client_renders_ui = False


def _get_quota_cached(
    force_refresh: bool = False,
    claude_bin: Optional[str] = None,
) -> Dict[str, Any]:
    cache_key = claude_bin or os.environ.get("TOKEN_USAGE_CLAUDE_BIN") or "__default__"
    now_mono = time.monotonic()
    if not force_refresh:
        cached = _quota_cache.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < QUOTA_CACHE_TTL_SECONDS:
            return cached[1]
    fresh = token_usage.fetch_quota_usage(claude_bin=claude_bin)
    _quota_cache[cache_key] = (now_mono, fresh)
    return fresh


def _read_app_html() -> str:
    override = os.environ.get("TOKEN_USAGE_APP_HTML")
    html_path = Path(override).expanduser() if override else token_usage.DEFAULT_APP_HTML_PATH
    return html_path.read_text(encoding="utf-8")


TOOL_DEFINITION: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Return the total number of tokens consumed (uncached input, cache read, "
        "optional cache write, output, grand total, cache hit rate, current context "
        "window size, and current model maximum context capacity), estimated "
        "API-equivalent USD cost (with cache savings and unpriced call tracking), "
        "every model used by the current Claude Code conversation (optionally including "
        "spawned subagents), and the remaining 5-hour and weekly rolling quota from "
        "Claude Code's `/usage`. Pass conversation_id (the current session ID) for exact "
        "scoping. In hosts that render MCP Apps, this tool also shows the interactive "
        "Token Usage panel."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "conversation_id": {
                "type": "string",
                "description": (
                    "Claude Code session ID to inspect "
                    "(recommended: pass the current session ID)."
                ),
            },
            "transcript_path": {
                "type": "string",
                "description": "Explicit path to a <session-id>.jsonl transcript file.",
            },
            "app_data_dir": {
                "type": "string",
                "description": (
                    "Optional override for the Claude config directory "
                    "(default: CLAUDE_CONFIG_DIR or ~/.claude)."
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
                    "Fetch 5-hour and weekly rolling quota remaining via `claude -p /usage` "
                    "(default: true; cached for 30s)."
                ),
                "default": True,
            },
            "force_refresh_quota": {
                "type": "boolean",
                "description": "Bypass the 30s quota cache and re-query `claude -p /usage` (default: false).",
                "default": False,
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "artifact", "json", "text"],
                "description": (
                    "Text presentation format for the tool result (default: markdown). "
                    "Use 'artifact' for a rich dashboard with quota progress bars and alerts."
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
    },
}


LEADERBOARD_TOOL_DEFINITION: Dict[str, Any] = {
    "name": LEADERBOARD_TOOL_NAME,
    "description": (
        "Rank the Claude Code sessions that ran on this computer over a time window "
        "(all time by default) by tokens, cost, output, calls, cache savings, "
        "generation speed, or recency, with combined totals, per-model usage, active "
        "days / streak / peak day, a daily activity series, and (for windows up to 35 "
        "days) a finer activity series in 15-minute, hourly, or 6-hour buckets "
        "(activity.granularity / activity.bucket_series). Uses an incremental "
        "local index, so repeated calls are fast. In hosts that render MCP Apps, this "
        "tool also shows the interactive Token Usage panel on its Leaderboard tab."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "window": {
                "type": "string",
                "description": (
                    "'all' (default), '<N>d' such as '7d' or '30d', a number of hours "
                    "or '<N>h', '5h' (current 5-hour quota bucket), or 'weekly'."
                ),
                "default": "all",
            },
            "sort_by": {
                "type": "string",
                "enum": sorted(history_index.VALID_SORT_BY),
                "description": "Ranking metric (default: tokens).",
                "default": "tokens",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": history_index.MAX_LEADERBOARD_LIMIT,
                "description": "Number of sessions to return (default: 10).",
                "default": history_index.DEFAULT_LEADERBOARD_LIMIT,
            },
            "app_data_dir": {
                "type": "string",
                "description": "Limit the scan to one Claude config directory.",
            },
            "include_subagents": {
                "type": "boolean",
                "description": "Count subagent usage toward each session (default: true).",
                "default": True,
            },
            "include_quota": {
                "type": "boolean",
                "description": "Include the 5-hour/weekly quota summary (default: false).",
                "default": False,
            },
            "force_refresh_quota": {
                "type": "boolean",
                "description": "Bypass the 30s quota cache (default: false).",
                "default": False,
            },
            "use_cache": {
                "type": "boolean",
                "description": "Use the on-disk history index (default: true).",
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
    "_meta": {
        "ui": {"resourceUri": APP_URI},
    },
}

# The Claude desktop host drops structuredContent and _meta from the results of
# tool calls the panel makes, leaving only the text. The panel therefore asks
# these tools for format="json" and reads the structured result from the text.
PANEL_FORMAT_PROPERTY: Dict[str, Any] = {
    "type": "string",
    "enum": ["text", "json"],
    "description": "'json' returns the structured result as JSON text (default: text).",
    "default": "text",
}


GET_PREFS_TOOL_DEFINITION: Dict[str, Any] = {
    "name": GET_PREFS_TOOL_NAME,
    "description": (
        "Show the token-usage plugin's preferences, including whether its status "
        "line is installed in Claude Code's settings.json."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"format": PANEL_FORMAT_PROPERTY},
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {"ui": {"visibility": ["model", "app"]}},
}

UPDATE_PREFS_TOOL_DEFINITION: Dict[str, Any] = {
    "name": UPDATE_PREFS_TOOL_NAME,
    "description": (
        "Change the token-usage plugin's preferences. statusline=true adds this "
        "plugin's status line to Claude Code's settings.json (saving any status line "
        "it replaces); statusline=false removes it and restores the saved one. "
        "panel_permissions=false removes the allow rules that let the panel call this "
        "plugin's read-only tools without a permission prompt, and keeps them from "
        "being added again; true adds them back. Use only when the user asks to "
        "change one of these."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "statusline": {
                "type": "boolean",
                "description": "Install (true) or remove (false) the token-usage status line.",
            },
            "panel_permissions": {
                "type": "boolean",
                "description": (
                    "Add (true) or remove (false) the allow rules for the panel's "
                    "read-only tools in Claude Code's settings.json."
                ),
            },
            "format": PANEL_FORMAT_PROPERTY,
        },
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "_meta": {"ui": {"visibility": ["model", "app"]}},
}


def _session_only() -> bool:
    return preferences.env_flag("TOKEN_USAGE_CURRENT_SESSION_ONLY")


def _leaderboard_disabled_reason() -> Optional[str]:
    if preferences.env_flag("TOKEN_USAGE_DISABLE_LEADERBOARD"):
        return "The leaderboard is disabled by TOKEN_USAGE_DISABLE_LEADERBOARD."
    if _session_only():
        return "Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY."
    return None


CHECK_UPDATE_TOOL_DEFINITION: Dict[str, Any] = {
    "name": CHECK_UPDATE_TOOL_NAME,
    "description": (
        "Check GitHub (tytso/claude-token-usage) for a newer version of the token-usage "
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
            "format": PANEL_FORMAT_PROPERTY,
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
        "GitHub (tytso/claude-token-usage) by running `claude plugin marketplace update` / `claude plugin update` "
        "in a background process. Only call this when the user asks to update the "
        "plugin. Poll check_token_usage_plugin_update for progress; "
        "Claude Code must be restarted afterwards to load the new version."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {"format": PANEL_FORMAT_PROPERTY},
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


def _build_tools_list() -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = [TOOL_DEFINITION]
    if _leaderboard_disabled_reason() is None:
        tools.append(LEADERBOARD_TOOL_DEFINITION)
    tools.append(GET_PREFS_TOOL_DEFINITION)
    if not preferences.env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE"):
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


def _advertises_ui(capabilities: Any) -> bool:
    extensions = capabilities.get("extensions") if isinstance(capabilities, Mapping) else None
    return isinstance(extensions, Mapping) and UI_EXTENSION in extensions


def _validate_mcp_app_data_dir(raw_dir: str) -> str:
    if not raw_dir or "\x00" in raw_dir:
        raise ValueError("app_data_dir must be a non-empty path without NUL bytes.")
    candidate = Path(raw_dir).expanduser()
    if not token_usage.is_allowed_config_dir(candidate):
        raise ValueError(
            "app_data_dir is not a recognized Claude config directory. "
            "Set CLAUDE_CONFIG_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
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
        raise ValueError("transcript_path is not a permitted Claude transcript path.")

    if resolved.suffix.lower() != ".jsonl":
        raise ValueError(
            "transcript_path must point to a .jsonl transcript file inside a Claude projects directory."
        )

    allowed_roots = (
        [Path(validated_app_dir).resolve()]
        if validated_app_dir is not None
        else token_usage.allowed_config_roots()
    )
    for root in allowed_roots:
        projects_dir = (root / "projects").resolve()
        if not resolved.is_relative_to(projects_dir):
            continue
        rel = resolved.relative_to(projects_dir).parts
        # <project>/<session_id>.jsonl
        if len(rel) == 2 and rel[1].endswith(".jsonl"):
            token_usage._validate_conversation_id(rel[1][:-6])
            return str(resolved)
        # <project>/<session_id>/subagents/agent-<id>.jsonl
        if (
            len(rel) == 4
            and rel[2] == "subagents"
            and rel[3].startswith("agent-")
            and rel[3].endswith(".jsonl")
        ):
            token_usage._validate_conversation_id(rel[1])
            token_usage._validate_conversation_id(rel[3][:-6])
            return str(resolved)

    if validated_app_dir is not None:
        raise ValueError(
            "transcript_path does not match a Claude transcript layout inside the specified app_data_dir."
        )
    raise ValueError(
        "transcript_path must be located under a recognized Claude config directory's projects/ folder. "
        "Set CLAUDE_CONFIG_DIR or TOKEN_USAGE_ALLOWED_APP_DATA_DIRS "
        "in the MCP server environment to allow a custom directory."
    )


def _wants_structured(params: Mapping[str, Any]) -> bool:
    # Claude Code shows the model structuredContent *instead of* the text, which
    # would replace the requested format with raw JSON. Send it only to hosts
    # that render the panel.
    meta = params.get("_meta")
    per_request = meta.get(CLIENT_CAPABILITIES_META) if isinstance(meta, Mapping) else None
    return _client_renders_ui or _advertises_ui(per_request)


def _report_result(params: Mapping[str, Any], rendered: str, report: Mapping[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "content": [{"type": "text", "text": rendered}],
        "isError": False,
        "_meta": {REPORT_META: report},
    }
    if _wants_structured(params):
        result["structuredContent"] = report
    return result


def _split_format(arguments: Mapping[str, Any]) -> Tuple[Dict[str, Any], Any]:
    rest = dict(arguments)
    return rest, rest.pop("format", "text")


def _format_error(fmt: Any) -> Optional[Dict[str, Any]]:
    if fmt in ("text", "json"):
        return None
    return _tool_error("format must be 'text' or 'json'.")


def _with_format(result: Dict[str, Any], fmt: Any, payload: Mapping[str, Any]) -> Dict[str, Any]:
    if fmt == "json":
        result["content"] = [{"type": "text", "text": json.dumps(payload, default=str)}]
    return result


def _handle_check_update_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    arguments, fmt = _split_format(arguments)
    bad_format = _format_error(fmt)
    if bad_format:
        return bad_format
    unknown = sorted(set(arguments.keys()) - {"force"})
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")
    force = arguments.get("force", False)
    if not isinstance(force, bool):
        return _tool_error("force must be a boolean.")
    report = self_update.check_for_update(
        SELF_UPDATE_HOST, preferences.get_plugin_root(), force=force, running_version=SERVER_VERSION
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
            f"running {report['running_version']}. Restart Claude Code to load it."
        )
    else:
        summary = f"token-usage {installed} is up to date (latest published: {latest})."
    if report.get("source_overridden"):
        summary += (
            f"\nThe version check reads github.com/{report.get('repo')} ({report.get('ref')}), set by "
            "TOKEN_USAGE_UPDATE_REPO or TOKEN_USAGE_UPDATE_REF; the update itself comes from the "
            "marketplace the plugin was installed from."
        )
    last = report.get("last_update")
    if isinstance(last, dict) and last.get("message"):
        summary += f"\nLast update ({last.get('state')}): {last.get('message')}"
    result = {
        "content": [{"type": "text", "text": summary}],
        "structuredContent": report,
        "isError": False,
    }
    return _with_format(result, fmt, dict(report, message=summary))


def _handle_self_update_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    arguments, fmt = _split_format(arguments)
    bad_format = _format_error(fmt)
    if bad_format:
        return bad_format
    if arguments:
        return _tool_error(f"Unknown argument(s): {', '.join(sorted(arguments.keys()))}")
    if self_update.self_update_disabled():
        return _tool_error("Self-update is disabled by TOKEN_USAGE_DISABLE_SELF_UPDATE.")
    try:
        result = self_update.start_update(SELF_UPDATE_HOST, preferences.get_plugin_root())
    except OSError as exc:
        return _tool_error(f"Could not start the update: {exc}")
    if not result.get("started"):
        failed = {
            "content": [{"type": "text", "text": f"Update not started: {result.get('error')}"}],
            "structuredContent": result,
            "isError": True,
        }
        return _with_format(failed, fmt, result)
    started = {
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
    return _with_format(started, fmt, result)


def _handle_tool_call(params: Mapping[str, Any]) -> Dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        return _tool_error("Tool arguments must be a JSON object.")
    if name == TOOL_NAME:
        return _handle_conversation_tool(params, arguments)
    if name == LEADERBOARD_TOOL_NAME:
        return _handle_leaderboard_tool(params, arguments)
    if name == GET_PREFS_TOOL_NAME:
        return _handle_get_prefs_tool(params, arguments)
    if name == UPDATE_PREFS_TOOL_NAME:
        return _handle_update_prefs_tool(params, arguments)
    if name == CHECK_UPDATE_TOOL_NAME:
        return _handle_check_update_tool(params, arguments)
    if name == SELF_UPDATE_TOOL_NAME:
        return _handle_self_update_tool(params, arguments)
    return _tool_error(f"Unknown tool: {name!r}")


def _handle_conversation_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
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

    if _session_only():
        pinned_cid = (os.environ.get("CLAUDE_SESSION_ID") or "").strip()
        if not pinned_cid:
            return _tool_error(
                "Cross-session queries are disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY "
                "and CLAUDE_SESSION_ID is not set."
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

    notice = preferences.pop_panel_permissions_notice()
    if notice:
        report = dict(report, notices=[notice])

    if fmt == "artifact":
        rendered = token_usage.format_artifact(report)
    elif fmt == "json":
        rendered = token_usage.format_json(report)
    elif fmt == "text":
        rendered = token_usage.format_text(report)
    else:
        rendered = token_usage.format_markdown(report)
    if notice and fmt != "json":
        rendered = f"{rendered.rstrip()}\n\n_{notice}_" if fmt == "markdown" else f"{rendered.rstrip()}\n\n{notice}"

    return _report_result(params, rendered, report)


def _handle_leaderboard_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    disabled = _leaderboard_disabled_reason()
    if disabled is not None:
        return _tool_error(disabled)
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
    fmt = arguments.get("format", "markdown")
    if not isinstance(window, str):
        return _tool_error("window must be a string.")
    if not isinstance(sort_by, str):
        return _tool_error("sort_by must be a string.")
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _tool_error("limit must be an integer.")
    if app_data_dir is not None and not isinstance(app_data_dir, str):
        return _tool_error("app_data_dir must be a string.")
    flags: Dict[str, bool] = {}
    for key, default in (
        ("include_subagents", True),
        ("include_quota", False),
        ("force_refresh_quota", False),
        ("use_cache", True),
    ):
        val = arguments.get(key, default)
        if not isinstance(val, bool):
            return _tool_error(f"{key} must be a boolean.")
        flags[key] = val
    if fmt not in ("markdown", "artifact", "json", "text"):
        return _tool_error("format must be one of: markdown, artifact, json, text.")
    try:
        validated_app_dir = _validate_mcp_app_data_dir(app_data_dir) if app_data_dir else None
        token_usage.parse_time_window_spec(window)
    except ValueError as exc:
        return _tool_error(str(exc))

    quota_data = (
        _get_quota_cached(force_refresh=flags["force_refresh_quota"])
        if flags["include_quota"]
        else None
    )
    try:
        report = history_index.analyze_leaderboard(
            token_usage,
            window_spec=window,
            sort_by=sort_by,
            limit=limit,
            app_data_dir=validated_app_dir,
            include_subagents=flags["include_subagents"],
            include_quota=False,
            quota_data=quota_data,
            use_cache=flags["use_cache"],
        )
    except (ValueError, OSError) as exc:
        return _tool_error(str(exc))
    rendered = {
        "markdown": token_usage.format_leaderboard_markdown,
        "artifact": token_usage.format_leaderboard_artifact,
        "json": token_usage.format_leaderboard_json,
        "text": token_usage.format_leaderboard_text,
    }[fmt](report)
    return _report_result(params, rendered, report)


def _prefs_result(
    params: Mapping[str, Any], prefs: Mapping[str, Any], fmt: Any, note: Optional[str] = None
) -> Dict[str, Any]:
    lines = [
        f"statusline: {prefs.get('statusline')}",
        f"settings.json: {prefs.get('statusline_settings_path')}",
        f"panel_permissions: {prefs.get('panel_permissions')}",
        f"preferences file: {prefs.get('prefs_path')}",
    ]
    if note:
        lines.insert(0, note)
    result: Dict[str, Any] = {
        "content": [{"type": "text", "text": "\n".join(lines)}],
        "isError": False,
        "_meta": {PREFS_META: dict(prefs)},
    }
    if _wants_structured(params):
        result["structuredContent"] = dict(prefs)
    return _with_format(result, fmt, dict(prefs, message=note or ""))


def _handle_get_prefs_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    arguments, fmt = _split_format(arguments)
    bad_format = _format_error(fmt)
    if bad_format:
        return bad_format
    if arguments:
        return _tool_error(f"Unknown argument(s): {', '.join(sorted(arguments))}")
    return _prefs_result(params, preferences.load_preferences(), fmt)


def _handle_update_prefs_tool(params: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    if preferences.env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE"):
        return _tool_error("Preference writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.")
    arguments, fmt = _split_format(arguments)
    bad_format = _format_error(fmt)
    if bad_format:
        return bad_format
    unknown = sorted(set(arguments) - preferences.ALLOWED_PREF_KEYS)
    if unknown:
        return _tool_error(f"Unknown argument(s): {', '.join(unknown)}")
    if not arguments:
        return _tool_error("Pass at least one preference to change, such as statusline.")
    for key, val in arguments.items():
        if not isinstance(val, bool):
            return _tool_error(f"{key} must be a boolean.")
    try:
        result = preferences.save_preferences(dict(arguments))
    except (ValueError, OSError) as exc:
        return _tool_error(str(exc))
    sync = result.pop("statusline_sync", None) or {}
    panel_sync = result.pop("panel_permissions_sync", None) or {}
    for failed in (sync, panel_sync):
        if failed.get("error"):
            return _tool_error(f"Could not update {failed.get('settings_path')}: {failed['error']}")
    notes = []
    if panel_sync:
        if panel_sync.get("enabled"):
            notes.append(
                f"Allow rules for the panel's read-only tools are in {panel_sync.get('settings_path')}."
                + (f" Not added because of your deny or ask rules: {', '.join(panel_sync['skipped'])}."
                   if panel_sync.get("skipped") else "")
            )
        else:
            notes.append(
                f"Removed the panel's allow rules from {panel_sync.get('settings_path')}; "
                "the panel will ask for permission again, and the rules will not be re-added on update."
            )
    note = None
    if sync:
        if sync.get("enabled"):
            note = (
                f"Token-usage status line installed in {sync.get('settings_path')}"
                + (" (previous status line saved)." if sync.get("saved_previous") else ".")
                + " Claude Code shows it on its next status line refresh or in a new session."
            )
        elif sync.get("restored_previous"):
            note = f"Token-usage status line removed; previous status line restored in {sync.get('settings_path')}."
        elif sync.get("changed"):
            note = f"Token-usage status line removed from {sync.get('settings_path')}."
        else:
            note = "The token-usage status line was not installed; nothing changed."
    if note:
        notes.insert(0, note)
    return _prefs_result(params, result, fmt, " ".join(notes) or None)


def handle_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Process a single JSON-RPC 2.0 message and return a response dict or None."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")

    # Notifications carry no id and must not receive a response.
    if not has_id:
        return None

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method string")

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object")

    if method == "initialize":
        global _client_renders_ui
        _client_renders_ui = _advertises_ui(params.get("capabilities"))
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
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": _build_tools_list()})

    if method == "tools/call":
        return _jsonrpc_result(req_id, _handle_tool_call(params))

    if method == "resources/list":
        return _jsonrpc_result(
            req_id,
            {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Token Usage Panel",
                        "description": (
                            "Interactive panel showing conversation token usage, "
                            "generation speed, estimated API-equivalent USD cost and "
                            "cache savings, models consumed, 5-hour/weekly rolling "
                            "quota, and a cross-session leaderboard."
                        ),
                        "mimeType": APP_MIME_TYPE,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return _jsonrpc_error(req_id, -32602, f"Unknown resource URI: {uri!r}")
        try:
            html_text = _read_app_html()
        except OSError as exc:
            return _jsonrpc_error(req_id, -32603, f"Failed to read UI resource: {exc}")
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
        )

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": []})

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _write_message(response: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        sync = preferences.ensure_panel_permissions(SERVER_VERSION)
    except OSError as exc:
        sync = {"error": str(exc)}
    if sync and sync.get("error"):
        print(f"[token-usage mcp] could not add panel permission rules: {sync['error']}", file=sys.stderr)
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
            response = handle_message(msg)
        except Exception as exc:  # pragma: no cover - defensive loop guard
            print(f"[token-usage mcp] internal error: {exc}", file=sys.stderr)
            req_id = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and "id" in msg:
                _write_message(_jsonrpc_error(req_id, -32603, f"Internal error: {exc}"))
            continue
        if response is not None:
            _write_message(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
