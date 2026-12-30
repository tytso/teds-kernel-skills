#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""CLI entry point for opt-in detailed cost breakdowns and security settings.

Kept separate from scripts/token_usage.py so pre-approved report command rules
cannot invoke prompt-excerpt disclosure or mutate security settings.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import preferences  # noqa: E402
import token_usage  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate an opt-in detailed cost breakdown with bounded user-prompt excerpts, "
            "or manage persisted security settings (prompt_excerpt_policy and panel permissions)."
        )
    )
    parser.add_argument("--conversation-id", help="Conversation ID to analyze.")
    parser.add_argument("--transcript-path", help="Path to a specific transcript JSONL.")
    parser.add_argument("--app-data-dir", help="Claude config directory override.")
    parser.add_argument("--no-subagents", action="store_true", help="Exclude subagent usage.")
    parser.add_argument("--top", type=int, default=None, help="Number of spikes and turns (1-50).")
    parser.add_argument(
        "--format",
        choices=("text", "markdown", "json", "html"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument("--output", help="Write report to a file in the plugin's reports directory (requires allow_export=true).")
    parser.add_argument("--show-policy", action="store_true", help="Show the current security settings.")
    parser.add_argument("--disable-excerpts", action="store_true", help="Revoke prompt excerpt access immediately.")
    parser.add_argument(
        "--enable-excerpts",
        choices=("conversation", "all_local"),
        help="Opt in to prompt excerpts for one conversation or all local conversations.",
    )
    parser.add_argument(
        "--visibility",
        choices=("model", "app_only"),
        default="model",
        help="Visibility scope when enabling excerpts (default: model).",
    )
    parser.add_argument(
        "--allow-export",
        action="store_true",
        help="Also allow exporting detailed reports with prompt excerpts to files/HTML.",
    )
    parser.add_argument("--transcript-root", help="Optional canonical transcript root to bind the excerpt policy to.")
    parser.add_argument("--enable-panel-permissions", action="store_true", help="Opt in to safe read-only panel allow rules.")
    parser.add_argument("--disable-panel-permissions", action="store_true", help="Remove plugin-managed safe panel allow rules.")
    parser.add_argument("--enable-detailed-panel-permissions", action="store_true", help="Opt in to unattended detailed breakdown allow rule.")
    parser.add_argument("--disable-detailed-panel-permissions", action="store_true", help="Remove plugin-managed detailed breakdown allow rule.")
    return parser


def main(argv: Optional[List[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    environ = env if env is not None else os.environ
    try:
        # Settings and the policy to check belong to the profile being read.
        if args.app_data_dir is not None:
            environ = preferences.env_for_config_dir(args.app_data_dir, env=environ)
        preferences.require_valid_profile(env=environ)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.show_policy:
        prefs = preferences.load_preferences(env=environ)
        out = {
            "prompt_excerpt_policy": prefs["prompt_excerpt_policy"],
            "panel_permissions": prefs["panel_permissions"],
            "panel_permissions_requested": prefs["panel_permissions_requested"],
            "detailed_panel_permissions": prefs["detailed_panel_permissions"],
            "detailed_panel_permissions_requested": prefs["detailed_panel_permissions_requested"],
            "writes_disabled": prefs["writes_disabled"],
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.disable_excerpts and args.enable_excerpts:
        print("Error: --disable-excerpts and --enable-excerpts cannot be used together.", file=sys.stderr)
        return 2
    if args.enable_panel_permissions and args.disable_panel_permissions:
        print("Error: --enable-panel-permissions and --disable-panel-permissions conflict.", file=sys.stderr)
        return 2
    if args.enable_detailed_panel_permissions and args.disable_detailed_panel_permissions:
        print("Error: --enable-detailed-panel-permissions and --disable-detailed-panel-permissions conflict.", file=sys.stderr)
        return 2

    updates: Dict[str, Any] = {}
    if args.disable_excerpts:
        updates["prompt_excerpt_policy"] = {"enabled": False}
    elif args.enable_excerpts:
        updates["prompt_excerpt_policy"] = {
            "enabled": True,
            "scope": args.enable_excerpts,
            "conversation_id": args.conversation_id if args.enable_excerpts == "conversation" else None,
            "transcript_root": args.transcript_root,
            "visibility": args.visibility,
            "allow_export": bool(args.allow_export),
        }
    if args.enable_panel_permissions:
        updates["panel_permissions"] = True
    elif args.disable_panel_permissions:
        updates["panel_permissions"] = False
    if args.enable_detailed_panel_permissions:
        updates["detailed_panel_permissions"] = True
    elif args.disable_detailed_panel_permissions:
        updates["detailed_panel_permissions"] = False

    if updates:
        try:
            if "prompt_excerpt_policy" in updates:
                token_usage.check_excerpt_policy_root(updates["prompt_excerpt_policy"], env=environ)
                token_usage.check_restricted_settings(updates, env=environ)
            prefs = preferences.save_security_settings(updates, env=environ)
        except (ValueError, PermissionError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(prefs, indent=2))
        return 0

    try:
        token_usage.apply_cli_session_policy(args, env=environ)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        tx_path, resolved_cid, _ = token_usage.resolve_transcript_path(
            transcript_path=args.transcript_path,
            conversation_id=args.conversation_id,
            app_data_dir=args.app_data_dir,
            env=environ,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    prefs = preferences.load_preferences(env=environ)
    policy = prefs.get("prompt_excerpt_policy") or {}
    is_export = bool(args.output or args.format == "html")
    root_str = str(tx_path.parent.resolve())
    allowed, reason = preferences.is_detailed_breakdown_authorized(
        policy,
        conversation_id=resolved_cid,
        transcript_root=root_str,
        require_model_visible=False,
        require_export=is_export,
    )
    if not allowed:
        print(f"Error: {reason}", file=sys.stderr)
        return 2

    try:
        report = token_usage.analyze_conversation(
            transcript_path=str(tx_path),
            conversation_id=resolved_cid,
            app_data_dir=args.app_data_dir,
            include_subagents=not args.no_subagents,
            include_quota=False,
            env=environ,
            include_breakdown=True,
            full_breakdown=True,
            breakdown_top=args.top,
            include_prompt_previews=True,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        rendered = json.dumps(report, indent=2) + "\n"
    elif args.format == "html":
        rendered = token_usage.format_html(report)
    elif args.format == "markdown":
        rendered = token_usage.format_breakdown_markdown(report) + "\n"
    else:
        rendered = token_usage.format_breakdown_text(report) + "\n"

    if args.output:
        try:
            token_usage._write_output(rendered, args.output, env=environ)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
