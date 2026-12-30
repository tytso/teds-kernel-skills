#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Generation speed telemetry (effective output tokens/sec) for Claude Code.

Claude Code writes a `timestamp` on every transcript line. A response's
duration is measured from the user or tool_result line that precedes its first
line (the moment the request was sent) to its last line (the moment its final
content block finished streaming). That makes the speed an *effective* rate:
it includes time to first token and, for responses whose tool calls start
while the response is still streaming, some tool run time. Every response is
measured, including final text-only turns.

The status line payload's `cost.total_api_duration_ms` gives a second,
session-level estimate that is used when no response could be measured.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

MIN_DURATION_SECONDS = 0.05
MAX_DURATION_SECONDS = 600.0
# A response this short that produced fewer tokens than this is mostly
# latency noise, so it is not measured.
SHORT_DURATION_SECONDS = 1.0
MIN_TOKENS_FOR_SHORT_DURATION = 20
MAX_RECENT_STEPS = 20

SOURCE_TRANSCRIPT = "transcript_timestamps"
SOURCE_STATUSLINE = "statusline_api_duration"


def _parse_iso_ts(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def record_duration_seconds(rec: Mapping[str, Any]) -> Optional[float]:
    """Return a usable generation duration for one response record, or None."""
    start = _parse_iso_ts(rec.get("turn_start"))
    end = _parse_iso_ts(rec.get("turn_end"))
    if start is None or end is None:
        return None
    dt = (end - start).total_seconds()
    if not math.isfinite(dt) or dt < MIN_DURATION_SECONDS or dt > MAX_DURATION_SECONDS:
        return None
    out_tokens = int(rec.get("output_tokens") or 0)
    if dt <= SHORT_DURATION_SECONDS and out_tokens < MIN_TOKENS_FOR_SHORT_DURATION:
        return None
    return dt


def _tps(rec: Mapping[str, Any], duration: Optional[float]) -> Optional[float]:
    out_tokens = int(rec.get("output_tokens") or 0)
    if duration is None or out_tokens <= 0:
        return None
    tps = out_tokens / duration
    return tps if math.isfinite(tps) and tps > 0 else None


def record_tps(rec: Mapping[str, Any]) -> Optional[float]:
    """Return one response's output tokens per second, or None if not measurable."""
    return _tps(rec, record_duration_seconds(rec))


def empty_speed_summary(total_calls: int = 0) -> Dict[str, Any]:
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
        "per_model": {},
        "recent_steps": [],
    }


def compute_speed(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Summarize generation speed over counted usage records.

    Records are the per-response dicts built by token_usage._usage_record, with
    `turn_start` / `turn_end` timestamps attached by the transcript reader.
    """
    recs = [r for r in records if int(r.get("output_tokens") or 0) > 0]
    total_calls = len(recs)
    measured: List[Dict[str, Any]] = []
    for rec in recs:
        duration = record_duration_seconds(rec)
        tps = _tps(rec, duration)
        if duration is None or tps is None:
            continue
        out_tokens = int(rec.get("output_tokens") or 0)
        measured.append(
            {
                "model": str(rec.get("model") or "unknown"),
                "output_tokens": out_tokens,
                "duration_s": round(duration, 2),
                "tps": round(tps, 1),
                "source": SOURCE_TRANSCRIPT,
                "created_at": rec.get("turn_end") or rec.get("created_at"),
            }
        )

    if not measured:
        return empty_speed_summary(total_calls)

    measured.sort(key=lambda s: str(s.get("created_at") or ""))
    total_out = sum(s["output_tokens"] for s in measured)
    total_dur = sum(s["duration_s"] for s in measured)
    tps_vals = [s["tps"] for s in measured]

    per_model_raw: Dict[str, List[Dict[str, Any]]] = {}
    for s in measured:
        per_model_raw.setdefault(s["model"], []).append(s)
    per_model: Dict[str, Dict[str, Any]] = {}
    for model, steps in per_model_raw.items():
        m_out = sum(x["output_tokens"] for x in steps)
        m_dur = sum(x["duration_s"] for x in steps)
        m_tps = [x["tps"] for x in steps]
        per_model[model] = {
            "avg_tps": round(m_out / m_dur, 1) if m_dur > 0 else None,
            "median_tps": round(statistics.median(m_tps), 1),
            "peak_tps": round(max(m_tps), 1),
            "measured_calls": len(steps),
        }

    return {
        "available": True,
        "source": SOURCE_TRANSCRIPT,
        "weighted_avg_tps": round(total_out / total_dur, 1) if total_dur > 0 else None,
        "median_tps": round(statistics.median(tps_vals), 1),
        "peak_tps": round(max(tps_vals), 1),
        "latest_tps": measured[-1]["tps"],
        "avg_step_duration_s": round(total_dur / len(measured), 2),
        "measured_calls": len(measured),
        "total_calls": total_calls,
        "per_model": per_model,
        "recent_steps": measured[-MAX_RECENT_STEPS:],
    }


def speed_from_statusline_payload(
    payload: Mapping[str, Any],
    output_tokens: int,
) -> Optional[float]:
    """Session-level tok/s from the status line's `cost.total_api_duration_ms`.

    The API duration counts only this Claude Code process, while transcript
    totals include earlier runs of a resumed session, so this is a fallback for
    when no single response could be measured.
    """
    cost = payload.get("cost")
    if not isinstance(cost, Mapping):
        return None
    raw_ms = cost.get("total_api_duration_ms")
    if isinstance(raw_ms, bool) or not isinstance(raw_ms, (int, float)):
        return None
    seconds = float(raw_ms) / 1000.0
    if not math.isfinite(seconds) or seconds < MIN_DURATION_SECONDS or output_tokens <= 0:
        return None
    tps = output_tokens / seconds
    return round(tps, 1) if math.isfinite(tps) and tps > 0 else None
