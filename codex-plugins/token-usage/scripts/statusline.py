#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Codex TUI status line provider: renders token, cost and limit usage.

Codex reads a statusline provider through MCP: the plugin's MCP server
advertises a statusline entrypoint, and on each `resources/read` Codex passes
a snapshot of the displayed thread (`com.openai/codex-statusline-state`). This
module turns that snapshot, plus this plugin's own analysis of the thread's
rollout, into the UI tree Codex renders in the footer.

Run directly, it reads a snapshot from stdin and prints the tree (`--json`)
or a one-line text summary, which is handy for testing a provider by hand.
"""

from __future__ import annotations

import json
import math
import os
import sys
from typing import Any, Dict, List, Mapping, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import token_usage  # noqa: E402

# Limits Codex places on a statusline response (UI extensions protocol v1).
MAX_TREE_BYTES = 64 * 1024
MAX_TEXT_BYTES = 16 * 1024
MAX_NODES = 256
MAX_DEPTH = 16
LOW_LIMIT_PERCENT = 20.0
WARN_LIMIT_PERCENT = 50.0


def _text(children: List[Any], color: Optional[str] = None) -> Dict[str, Any]:
    node: Dict[str, Any] = {"type": "text", "children": children}
    if color:
        node["props"] = {"color": color}
    return node


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _clean(text: Any, limit: int = 48) -> str:
    out = token_usage._strip_control_chars(str(text))
    return out if len(out) <= limit else out[: limit - 1] + "…"


def _snapshot_totals(thread: Mapping[str, Any]) -> Optional[int]:
    usage = thread.get("usage")
    total = usage.get("total") if isinstance(usage, Mapping) else None
    if not isinstance(total, Mapping):
        return None
    parts = [
        _num(total.get(k))
        for k in ("total_input_tokens", "output_tokens")
    ]
    if all(p is None for p in parts):
        return None
    return int(sum(p or 0 for p in parts))


def _limit_badges(
    rate_limits: Any,
    report_quota: Optional[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Badges for the 5-hour / weekly (or other) windows, most constrained first."""
    quota: Optional[Mapping[str, Any]] = None
    if isinstance(rate_limits, list) and rate_limits:
        quota = token_usage.quota_from_rate_limits(
            [r for r in rate_limits if isinstance(r, Mapping)],
            observed_at=None,
            source="Codex statusline snapshot",
        )
    if (quota is None or not quota.get("available")) and report_quota:
        quota = report_quota
    if not quota or not quota.get("available"):
        return []
    badges: List[Dict[str, Any]] = []
    show_group = len(quota.get("groups") or []) > 1
    for group in quota.get("groups") or []:
        for bucket in group.get("buckets") or []:
            pct = _num(bucket.get("remaining_percent"))
            if pct is None:
                continue
            color = (
                "danger"
                if pct < LOW_LIMIT_PERCENT
                else "warning" if pct < WARN_LIMIT_PERCENT else "success"
            )
            window = str(bucket.get("window") or "")
            label = {"5h": "5h", "weekly": "wk"}.get(window) or _clean(
                bucket.get("window_label") or "limit", 10
            )
            if show_group:
                label = f"{_clean(group.get('name') or '', 12)} {label}"
            badges.append(
                {
                    "type": "badge",
                    "props": {"color": color},
                    "children": [f"{label} {pct:.0f}% left"],
                }
            )
            if len(badges) >= 4:
                return badges
    return badges


def build_statusline_tree(
    state: Optional[Mapping[str, Any]],
    report: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Return the footer UI tree for a Codex statusline snapshot.

    `report` is this plugin's analysis of the snapshot's thread (from
    `token_usage.analyze_conversation`), or None when the rollout could not be
    read yet; the snapshot's own counts are used then.
    """
    state = state if isinstance(state, Mapping) else {}
    thread = state.get("thread") if isinstance(state.get("thread"), Mapping) else {}
    account = state.get("account") if isinstance(state.get("account"), Mapping) else {}
    items: List[Any] = []

    model = thread.get("model") if isinstance(thread.get("model"), Mapping) else {}
    model_name = model.get("display_name") or model.get("id")
    if isinstance(model_name, str) and model_name.strip():
        reasoning = model.get("reasoning_level")
        label = _clean(model_name, 32)
        if isinstance(reasoning, str) and reasoning.strip():
            label += f" {_clean(reasoning, 12)}"
        items.append(_text([label], "status-model"))

    totals = None
    if report:
        totals = report.get("combined_totals") or report.get("totals")
    tokens = int(totals["total_tokens"]) if totals and totals.get("total_tokens") else _snapshot_totals(thread)
    if tokens:
        items.append(_text([f"{token_usage.format_compact_tokens(tokens)} tok"], "status-usage"))

    cost: Optional[float] = None
    partial = False
    if totals and totals.get("cost_usd") is not None:
        cost = float(totals["cost_usd"])
        partial = int(totals.get("unpriced_calls") or 0) > 0
    else:
        usage = thread.get("usage") if isinstance(thread.get("usage"), Mapping) else {}
        snap_cost = usage.get("cost") if isinstance(usage.get("cost"), Mapping) else {}
        cost = _num(snap_cost.get("total_cost_usd"))
    if cost is not None:
        items.append(
            _text(
                [token_usage.format_cost_usd(cost, partial=partial, compact=True)],
                "status-usage",
            )
        )

    ctx_pct: Optional[float] = None
    usage = thread.get("usage") if isinstance(thread.get("usage"), Mapping) else {}
    ctx = usage.get("context") if isinstance(usage.get("context"), Mapping) else {}
    ctx_pct = _num(ctx.get("used_percentage"))
    if ctx_pct is None and report:
        ctx_pct = _num(report.get("context_window_used_percent"))
    if ctx_pct is not None:
        items.append(
            _text(
                [f"ctx {ctx_pct:.0f}%"],
                "status-limit" if ctx_pct >= token_usage.CONTEXT_WARNING_PERCENT else "status-metadata",
            )
        )

    speed = report.get("speed") if report and isinstance(report.get("speed"), Mapping) else {}
    tps = _num(speed.get("weighted_avg_tps")) if speed.get("available") else None
    if tps is not None:
        items.append(_text([f"{tps:.0f} tok/s"], "status-metadata"))

    items.extend(
        _limit_badges(account.get("rate_limits"), report.get("quota") if report else None)
    )
    if not items:
        return None
    return {
        "type": "row",
        "props": {"gap": 1, "rowGap": 0, "wrap": "wrap"},
        "children": items,
    }


def check_tree_limits(tree: Any) -> None:
    """Raise ValueError if a tree breaks Codex's size, node or depth limits."""
    encoded = json.dumps(tree, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_TREE_BYTES:
        raise ValueError("statusline tree exceeds 64 KiB")
    nodes = 0
    text_bytes = 0

    def walk(node: Any, depth: int) -> None:
        nonlocal nodes, text_bytes
        if node is None:
            return
        if isinstance(node, str):
            text_bytes += len(node.encode("utf-8"))
            return
        nodes += 1
        if depth > MAX_DEPTH:
            raise ValueError("statusline tree is nested too deeply")
        for child in node.get("children") or []:
            walk(child, depth + 1)

    walk(tree, 0)
    if nodes > MAX_NODES:
        raise ValueError("statusline tree has too many nodes")
    if text_bytes > MAX_TEXT_BYTES:
        raise ValueError("statusline tree has too much text")


def tree_to_text(tree: Any) -> str:
    """Flatten a UI tree to plain text, one space between row items."""
    if tree is None:
        return ""
    if isinstance(tree, str):
        return tree
    parts = [tree_to_text(c) for c in tree.get("children") or []]
    sep = " " if tree.get("type") == "row" else ""
    return sep.join(p for p in parts if p)


def render_for_state(
    state: Optional[Mapping[str, Any]],
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Analyze the snapshot's thread and build its footer tree (never raises)."""
    thread = state.get("thread") if isinstance(state, Mapping) else None
    thread_id = thread.get("id") if isinstance(thread, Mapping) else None
    report: Optional[Dict[str, Any]] = None
    if isinstance(thread_id, str) and thread_id.strip():
        try:
            report = token_usage.analyze_conversation(
                conversation_id=thread_id.strip(),
                include_quota=False,
                env=env,
                include_breakdown=False,
            )
        except (FileNotFoundError, ValueError, OSError):
            report = None
    try:
        tree = build_statusline_tree(state, report)
        check_tree_limits(tree)
        return tree
    except (ValueError, TypeError, KeyError):
        return None


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        raw = sys.stdin.read().strip()
        state = json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError):
        state = {}
    tree = render_for_state(state if isinstance(state, Mapping) else {})
    if "--json" in args:
        print(json.dumps(tree))
    else:
        print(tree_to_text(tree) or "Tokens: 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
