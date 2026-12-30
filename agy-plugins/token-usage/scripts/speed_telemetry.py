#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Generation speed telemetry (Tier 1 transcript estimates + Tier 2 hook timing).

Computes per-step, per-model, and conversation-level effective generation speed
(tokens/sec) using:
  - Tier 1 (passive, default): elapsed wall time between a tool-calling
    PLANNER_RESPONSE step and the immediately following tool result step.
  - Tier 2 (opt-in hooks.json): millisecond-accurate PreInvocation/Stop timing
    records joined by exact step_index (initialNumSteps), also enabling final
    text-turn timing and live in-flight elapsed detection.
  - Tier 3 (forward-compatible): opportunistic parsing of host statusLine
    speed fields if provided.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import preferences  # noqa: E402

MIN_HOOK_DURATION_SECONDS = 0.05
MAX_DURATION_SECONDS = 600.0
TRANSCRIPT_MIN_TOKENS_AT_1S = 20
IN_FLIGHT_STALE_SECONDS = 300.0
MAX_RECENT_STEPS = 20
MAX_TELEMETRY_BYTES = 16 * 1024 * 1024  # 16 MiB defensive cap


def _parse_iso_ts(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if dt.year <= 1971:
        return None
    return dt


_VALID_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _sanitize_cid(cid: Optional[str]) -> Optional[str]:
    if not isinstance(cid, str):
        return None
    cleaned = cid.strip()
    if not cleaned or ".." in cleaned or not _VALID_CID_RE.match(cleaned):
        return None
    return cleaned


def load_hook_telemetry(
    conversation_id: Optional[str],
    env: Optional[Mapping[str, str]] = None,
    max_bytes: int = MAX_TELEMETRY_BYTES,
) -> List[Dict[str, Any]]:
    """Load Tier 2 hook timing events for a conversation, sorted by ts_ns."""
    cid = _sanitize_cid(conversation_id)
    if not cid:
        return []
    telemetry_dir = preferences.get_telemetry_dir(env=env)
    path = telemetry_dir / f"{cid}.jsonl"
    try:
        if path.is_symlink():
            return []
        resolved_dir = telemetry_dir.resolve()
        resolved_path = path.resolve()
        if not resolved_path.is_relative_to(resolved_dir) or not resolved_path.is_file():
            return []
        if resolved_path.stat().st_size > max_bytes:
            return []
    except OSError:
        return []
    events: List[Dict[str, Any]] = []
    try:
        with resolved_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev = obj.get("event")
                ts_ns = obj.get("ts_ns")
                if ev in ("start", "stop") and isinstance(ts_ns, int) and not isinstance(ts_ns, bool):
                    events.append(obj)
    except OSError:
        return []
    events.sort(key=lambda e: e["ts_ns"])
    return events


def _empty_speed_summary(total_calls: int = 0) -> Dict[str, Any]:
    return {
        "available": False,
        "source": None,
        "weighted_avg_tps": None,
        "median_tps": None,
        "peak_tps": None,
        "latest_tps": None,
        "avg_step_duration_s": None,
        "measured_calls": 0,
        "total_calls": int(total_calls),
        "in_flight": {
            "active": False,
            "elapsed_s": None,
            "model": None,
        },
        "per_model": {},
        "recent_steps": [],
    }


def _build_hook_index(
    events: List[Dict[str, Any]],
) -> Tuple[Dict[int, Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Index start events by step_index and attach paired stop timestamps."""
    by_step: Dict[int, Dict[str, Any]] = {}
    last_start: Optional[Dict[str, Any]] = None
    last_event: Optional[Dict[str, Any]] = None

    for idx, ev in enumerate(events):
        last_event = ev
        if ev["event"] == "start":
            stop_ts_ns: Optional[int] = None
            if idx + 1 < len(events) and events[idx + 1]["event"] == "stop":
                stop_ts_ns = events[idx + 1]["ts_ns"]
            entry = {
                "start_ts_ns": ev["ts_ns"],
                "stop_ts_ns": stop_ts_ns,
                "step_index": ev.get("step_index"),
                "model": ev.get("model"),
            }
            step_idx = ev.get("step_index")
            if isinstance(step_idx, int) and not isinstance(step_idx, bool):
                by_step[step_idx] = entry
            last_start = entry

    open_start = last_start if (last_event is not None and last_event["event"] == "start") else None
    return by_step, open_start


def compute_conversation_speed(
    steps: List[Dict[str, Any]],
    usage_records: List[Dict[str, Any]],
    conversation_id: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute conversation and per-model generation speed telemetry."""
    total_calls = len(usage_records)
    if total_calls == 0 and not conversation_id:
        return _empty_speed_summary(0)

    # Map step_index -> position in steps list
    pos_by_step_index: Dict[int, int] = {}
    for pos, step in enumerate(steps):
        sidx = step.get("step_index")
        if isinstance(sidx, int) and not isinstance(sidx, bool):
            pos_by_step_index[sidx] = pos

    hook_events = load_hook_telemetry(conversation_id, env=env)
    hook_by_step, open_start = _build_hook_index(hook_events)

    completed_step_indices = {
        rec["step_index"]
        for rec in usage_records
        if isinstance(rec.get("step_index"), int) and not isinstance(rec.get("step_index"), bool)
    }

    in_flight: Dict[str, Any] = {"active": False, "elapsed_s": None, "model": None}
    if open_start is not None:
        open_idx = open_start.get("step_index")
        already_completed = isinstance(open_idx, int) and open_idx in completed_step_indices
        if not already_completed:
            now_dt = now if now is not None else datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            elapsed_s = now_dt.timestamp() - (open_start["start_ts_ns"] / 1e9)
            if 0.0 <= elapsed_s <= IN_FLIGHT_STALE_SECONDS:
                in_flight = {
                    "active": True,
                    "elapsed_s": round(elapsed_s, 1),
                    "model": open_start.get("model") if isinstance(open_start.get("model"), str) else None,
                }

    measured_steps: List[Dict[str, Any]] = []
    sources_used: set[str] = set()

    for rec in usage_records:
        out_tokens = int(rec.get("output_tokens") or 0)
        if out_tokens <= 0:
            continue
        step_idx = rec.get("step_index")
        step_pos = pos_by_step_index.get(step_idx) if isinstance(step_idx, int) else None
        step_obj = steps[step_pos] if step_pos is not None else None

        has_tool_calls = bool(
            step_obj
            and isinstance(step_obj.get("tool_calls"), list)
            and len(step_obj["tool_calls"]) > 0
        )

        # Find immediately following tool-execution step if this step invoked tools.
        next_tool_dt: Optional[datetime] = None
        if has_tool_calls and step_pos is not None and step_pos + 1 < len(steps):
            nxt = steps[step_pos + 1]
            nxt_type = nxt.get("type")
            if nxt_type not in ("USER_INPUT", "PLANNER_RESPONSE"):
                next_tool_dt = _parse_iso_ts(nxt.get("created_at"))

        duration_s: Optional[float] = None
        source: Optional[str] = None

        # Tier 2: Check hook telemetry joined by exact step_index (initialNumSteps).
        hook_entry = hook_by_step.get(step_idx) if isinstance(step_idx, int) else None
        if hook_entry is not None:
            start_s = hook_entry["start_ts_ns"] / 1e9
            if hook_entry["stop_ts_ns"] is not None and not has_tool_calls:
                dt = (hook_entry["stop_ts_ns"] - hook_entry["start_ts_ns"]) / 1e9
                if MIN_HOOK_DURATION_SECONDS <= dt <= MAX_DURATION_SECONDS:
                    duration_s = dt
                    source = "hook_telemetry"
            elif next_tool_dt is not None:
                dt = next_tool_dt.timestamp() - start_s
                if MIN_HOOK_DURATION_SECONDS <= dt <= MAX_DURATION_SECONDS:
                    duration_s = dt
                    source = "hook_telemetry"

        # Tier 1: Fallback to transcript delta for tool-calling turns.
        if duration_s is None and next_tool_dt is not None:
            cur_dt = _parse_iso_ts(rec.get("created_at"))
            if cur_dt is not None:
                dt = (next_tool_dt - cur_dt).total_seconds()
                if 0.0 < dt <= MAX_DURATION_SECONDS:
                    if not (dt <= 1.0 and out_tokens < TRANSCRIPT_MIN_TOKENS_AT_1S):
                        duration_s = dt
                        source = "transcript_estimate"

        if duration_s is None or source is None:
            continue

        tps = out_tokens / duration_s
        if not math.isfinite(tps) or tps <= 0:
            continue

        # Kept on the record so the cost breakdown can show each call's speed.
        rec["tps"] = tps
        sources_used.add(source)
        measured_steps.append(
            {
                "step_index": step_idx,
                "model": rec.get("model") or "unknown",
                "output_tokens": out_tokens,
                "duration_s": round(duration_s, 2),
                "tps": round(tps, 1),
                "source": source,
                "created_at": rec.get("created_at"),
            }
        )

    if not measured_steps:
        summary = _empty_speed_summary(total_calls)
        summary["in_flight"] = in_flight
        return summary

    total_out = sum(s["output_tokens"] for s in measured_steps)
    total_dur = sum(s["duration_s"] for s in measured_steps)
    tps_vals = [s["tps"] for s in measured_steps]

    weighted_avg = round(total_out / total_dur, 1) if total_dur > 0 else None
    median_tps = round(statistics.median(tps_vals), 1)
    peak_tps = round(max(tps_vals), 1)
    latest_tps = measured_steps[-1]["tps"]
    avg_dur = round(total_dur / len(measured_steps), 2)

    if len(sources_used) == 1:
        agg_source: Optional[str] = next(iter(sources_used))
    elif len(sources_used) > 1:
        agg_source = "mixed"
    else:
        agg_source = None

    per_model_raw: Dict[str, List[Dict[str, Any]]] = {}
    for s in measured_steps:
        per_model_raw.setdefault(s["model"], []).append(s)

    per_model: Dict[str, Dict[str, Any]] = {}
    for m, m_steps in per_model_raw.items():
        m_out = sum(x["output_tokens"] for x in m_steps)
        m_dur = sum(x["duration_s"] for x in m_steps)
        m_tps = [x["tps"] for x in m_steps]
        per_model[m] = {
            "avg_tps": round(m_out / m_dur, 1) if m_dur > 0 else None,
            "median_tps": round(statistics.median(m_tps), 1),
            "peak_tps": round(max(m_tps), 1),
            "measured_calls": len(m_steps),
        }

    return {
        "available": True,
        "source": agg_source,
        "weighted_avg_tps": weighted_avg,
        "median_tps": median_tps,
        "peak_tps": peak_tps,
        "latest_tps": latest_tps,
        "avg_step_duration_s": avg_dur,
        "measured_calls": len(measured_steps),
        "total_calls": total_calls,
        "in_flight": in_flight,
        "per_model": per_model,
        "recent_steps": measured_steps[-MAX_RECENT_STEPS:],
    }


def extract_speed_from_statusline_payload(
    payload: Mapping[str, Any],
) -> Dict[str, Optional[float]]:
    """Tier 3: Opportunistically read host-provided streaming speed fields from statusLine stdin."""
    tps: Optional[float] = None
    ttft_ms: Optional[float] = None

    def _pos_float(val: Any) -> Optional[float]:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None

    speed_obj = payload.get("speed")
    if isinstance(speed_obj, Mapping):
        tps = _pos_float(
            speed_obj.get("tokens_per_second")
            or speed_obj.get("output_tokens_per_second")
            or speed_obj.get("tps")
        )
        ttft_ms = _pos_float(speed_obj.get("ttft_ms"))

    if tps is None:
        tps = _pos_float(
            payload.get("tokens_per_second")
            or payload.get("output_tokens_per_second")
        )
    if ttft_ms is None:
        ttft_ms = _pos_float(payload.get("ttft_ms"))

    return {"tps": tps, "ttft_ms": ttft_ms}
