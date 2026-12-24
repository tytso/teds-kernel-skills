#!/usr/bin/env python3
"""Zero-dependency stdio MCP server exposing Claude Code conversation token usage."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import token_usage  # noqa: E402

SERVER_NAME = "token-usage"
SERVER_VERSION = "1.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
TOOL_NAME = "get_conversation_token_usage"
APP_URI = "ui://token-usage/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
UI_EXTENSION = "io.modelcontextprotocol/ui"
CLIENT_CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
REPORT_META = "token-usage/report"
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


def _handle_tool_call(params: Mapping[str, Any]) -> Dict[str, Any]:
    name = params.get("name")
    if name != TOOL_NAME:
        return _tool_error(f"Unknown tool: {name!r}")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        return _tool_error("Tool arguments must be a JSON object.")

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

    if (os.environ.get("TOKEN_USAGE_CURRENT_SESSION_ONLY") or "").strip().lower() in ("1", "true", "yes", "on"):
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

    if fmt == "artifact":
        rendered = token_usage.format_artifact(report)
    elif fmt == "json":
        rendered = token_usage.format_json(report)
    elif fmt == "text":
        rendered = token_usage.format_text(report)
    else:
        rendered = token_usage.format_markdown(report)

    result: Dict[str, Any] = {
        "content": [{"type": "text", "text": rendered}],
        "isError": False,
        "_meta": {REPORT_META: report},
    }
    # Claude Code shows the model structuredContent *instead of* the text, which
    # would replace the requested format with raw JSON. Send it only to hosts
    # that render the panel.
    meta = params.get("_meta")
    per_request = meta.get(CLIENT_CAPABILITIES_META) if isinstance(meta, Mapping) else None
    if _client_renders_ui or _advertises_ui(per_request):
        result["structuredContent"] = report
    return result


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
        return _jsonrpc_result(req_id, {"tools": [TOOL_DEFINITION]})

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
                            "estimated API-equivalent USD cost and cache savings, "
                            "models consumed, and 5-hour/weekly rolling quota."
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
