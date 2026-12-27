#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Lightweight, fail-open Antigravity lifecycle hook for millisecond speed telemetry.

Handles PreInvocation and Stop hook events, appending compact JSONL timing
records to $PLUGIN_DATA/telemetry/<conversation_id>.jsonl. Always exits 0 and
emits a valid hook response so it never blocks agent execution.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import preferences  # noqa: E402

RETENTION_SECONDS = 14 * 24 * 3600
PRUNE_INTERVAL_SECONDS = 24 * 3600
_VALID_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _sanitize_cid(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cid = raw.strip()
    if not cid or ".." in cid or not _VALID_CID_RE.match(cid):
        return None
    return cid


def _maybe_prune_old_files(telemetry_dir: Path, now_s: float) -> None:
    marker = telemetry_dir / ".last_prune"
    try:
        if marker.is_symlink():
            return
        if marker.is_file() and (now_s - marker.stat().st_mtime) < PRUNE_INTERVAL_SECONDS:
            return
        cutoff = now_s - RETENTION_SECONDS
        for entry in telemetry_dir.iterdir():
            if entry.name.startswith(".") or entry.suffix != ".jsonl":
                continue
            try:
                if not entry.is_symlink() and entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(marker), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{int(now_s)}\n")
    except OSError:
        pass


def process_hook_payload(
    payload: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    now_ns: Optional[int] = None,
) -> Dict[str, Any]:
    """Record a hook timing event and return the appropriate protojson response."""
    event_name = str(payload.get("hookEventName") or "").strip()
    cid = _sanitize_cid(payload.get("conversationId"))
    ts_ns = now_ns if now_ns is not None else time.time_ns()

    if cid and event_name in ("PreInvocation", "Stop"):
        telemetry_dir = preferences.get_telemetry_dir(env=env)
        try:
            telemetry_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(telemetry_dir, 0o700)
            except OSError:
                pass
            record: Dict[str, Any]
            if event_name == "PreInvocation":
                record = {
                    "event": "start",
                    "ts_ns": ts_ns,
                    "step_index": payload.get("initialNumSteps"),
                    "invocation_num": payload.get("invocationNum"),
                    "model": payload.get("modelName"),
                }
            else:
                record = {
                    "event": "stop",
                    "ts_ns": ts_ns,
                    "reason": payload.get("terminationReason"),
                }
            target = telemetry_dir / f"{cid}.jsonl"
            if target.is_symlink():
                return {"decision": "allow"} if event_name == "Stop" else {"injectSteps": [], "terminationBehavior": ""}
            if not target.resolve().is_relative_to(telemetry_dir.resolve()):
                return {"decision": "allow"} if event_name == "Stop" else {"injectSteps": [], "terminationBehavior": ""}
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(target), flags, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            if event_name == "Stop":
                _maybe_prune_old_files(telemetry_dir, ts_ns / 1e9)
        except OSError:
            pass

    if event_name == "Stop":
        return {"decision": "allow"}
    return {"injectSteps": [], "terminationBehavior": ""}


def main() -> int:
    event_name = ""
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, Mapping):
            payload = {}
        event_name = str(payload.get("hookEventName") or "").strip()
        response = process_hook_payload(payload)
    except Exception:
        response = (
            {"decision": "allow"}
            if event_name == "Stop"
            else {"injectSteps": [], "terminationBehavior": ""}
        )
    sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
