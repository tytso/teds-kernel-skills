#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Audit common-plugins/model-catalog/overlays/antigravity.json for staleness, drift, and coverage gaps.

Checks performed:
  1. Placeholder integrity: every placeholders.<id>.modelId resolves to a priced model
     and a known context window in the compiled Antigravity model_catalog.json.
  2. Canonical override diff: compares google_antigravity overrides against
     canonical_models.json to flag redundant overrides or base input/output drift.
  3. Local transcript scan (unless --no-transcripts): inspects local Antigravity
     transcripts under ~/.gemini/antigravity/brain/ for any model IDs or
     MODEL_PLACEHOLDER_* identifiers that are currently unpriced or lack context limits.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CANONICAL_PATH = REPO_ROOT / "common-plugins" / "model-catalog" / "canonical_models.json"
AGY_OVERLAY_PATH = REPO_ROOT / "common-plugins" / "model-catalog" / "overlays" / "antigravity.json"
AGY_TOKEN_USAGE_PATH = REPO_ROOT / "agy-plugins" / "token-usage" / "scripts" / "token_usage.py"
DEFAULT_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"


def _load_agy_module():
    spec = importlib.util.spec_from_file_location("agy_token_usage_audit", AGY_TOKEN_USAGE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agy_token_usage_audit"] = mod
    spec.loader.exec_module(mod)
    return mod


def check_placeholders(overlay: Mapping[str, Any], agy_mod: Any) -> Tuple[List[str], List[str]]:
    """Return (unpriced_placeholders, missing_context_placeholders)."""
    cat = agy_mod.load_pricing_catalog()
    unpriced: List[str] = []
    no_ctx: List[str] = []
    for ph_id, spec in sorted((overlay.get("placeholders") or {}).items()):
        target = spec.get("modelId") if isinstance(spec, Mapping) else None
        rate, _ = agy_mod.resolve_model_pricing(ph_id, pricing_catalog=cat)
        if rate is None:
            unpriced.append(f"{ph_id} -> {target!r}")
        ctx, _ = agy_mod.resolve_model_max_context(ph_id, pricing_catalog=cat)
        if ctx is None:
            no_ctx.append(f"{ph_id} -> {target!r}")
    return unpriced, no_ctx


def check_canonical_overrides(
    canonical: Mapping[str, Any],
    overlay: Mapping[str, Any],
) -> Tuple[List[str], List[str]]:
    """Return (redundant_overrides, base_rate_diffs)."""
    canon_models = canonical.get("models") or {}
    redundant: List[str] = []
    base_diffs: List[str] = []

    for mid, ov in sorted((overlay.get("model_overrides") or {}).items()):
        if mid not in canon_models:
            continue
        cm = canon_models[mid]
        ov_agy = (ov.get("channels") or {}).get("google_antigravity")
        if not isinstance(ov_agy, Mapping):
            continue
        direct_ch = next(
            (c for c in ("google_gemini", "anthropic_direct", "openai_direct") if c in (cm.get("channels") or {})),
            None,
        )
        if not direct_ch:
            continue
        direct = cm["channels"][direct_ch]
        if ov_agy == direct:
            redundant.append(f"{mid} (identical to {direct_ch})")
            continue
        diffs = []
        for field in ("input", "cache", "output"):
            if ov_agy.get(field) != direct.get(field):
                diffs.append(f"{field}: agy={ov_agy.get(field)} vs {direct_ch}={direct.get(field)}")
        if diffs:
            base_diffs.append(f"{mid}: " + ", ".join(diffs))

    return redundant, base_diffs


def scan_local_transcripts(
    brain_dir: Path,
    agy_mod: Any,
) -> Tuple[Counter[str], Counter[str], int]:
    """Scan local transcript.jsonl files for unpriced models or models missing context limits."""
    unpriced: Counter[str] = Counter()
    no_ctx: Counter[str] = Counter()
    scanned_files = 0
    if not brain_dir.is_dir():
        return unpriced, no_ctx, scanned_files

    cat = agy_mod.load_pricing_catalog()
    for tx_path in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
        scanned_files += 1
        try:
            with tx_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "model" not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, Mapping):
                        continue
                    model = rec.get("model")
                    if not model and isinstance(rec.get("usage"), Mapping):
                        model = rec["usage"].get("model")
                    if not isinstance(model, str) or not model.strip():
                        continue
                    m = model.strip()
                    if m.lower() == "unknown":
                        continue
                    rate, _ = agy_mod.resolve_model_pricing(m, pricing_catalog=cat)
                    if rate is None:
                        unpriced[m] += 1
                    ctx, _ = agy_mod.resolve_model_max_context(m, pricing_catalog=cat)
                    if ctx is None:
                        no_ctx[m] += 1
        except OSError:
            continue

    return unpriced, no_ctx, scanned_files


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Audit common-plugins/model-catalog/overlays/antigravity.json.")
    parser.add_argument(
        "--brain-dir",
        type=Path,
        default=DEFAULT_BRAIN_DIR,
        help=f"Antigravity brain directory to scan for transcripts (default: {DEFAULT_BRAIN_DIR}).",
    )
    parser.add_argument(
        "--no-transcripts",
        action="store_true",
        help="Skip scanning local Antigravity transcripts.",
    )
    args = parser.parse_args(argv)

    canonical = json.loads(CANONICAL_PATH.read_text(encoding="utf-8"))
    overlay = json.loads(AGY_OVERLAY_PATH.read_text(encoding="utf-8"))
    agy_mod = _load_agy_module()

    unpriced_ph, no_ctx_ph = check_placeholders(overlay, agy_mod)
    redundant, base_diffs = check_canonical_overrides(canonical, overlay)

    print("# Antigravity Overlay Audit")
    print()
    print(f"## 1. Placeholder Integrity ({len(overlay.get('placeholders') or {})} total)")
    print(f"- Unpriced placeholders: {len(unpriced_ph)}")
    for item in unpriced_ph:
        print(f"  - {item}")
    print(f"- Placeholders missing context window: {len(no_ctx_ph)}")
    for item in no_ctx_ph:
        print(f"  - {item}")
    print()

    print("## 2. Canonical Override Drift")
    print(f"- Redundant overrides (identical to canonical direct channel): {len(redundant)}")
    for item in redundant:
        print(f"  - {item}")
    print(f"- Base input/cache/output rate differences vs canonical: {len(base_diffs)}")
    for item in base_diffs:
        print(f"  - {item}")
    print()

    exit_code = 1 if (unpriced_ph or no_ctx_ph) else 0

    if not args.no_transcripts:
        unpriced_tx, no_ctx_tx, n_files = scan_local_transcripts(args.brain_dir, agy_mod)
        print(f"## 3. Local Transcript Coverage ({n_files} transcript files scanned)")
        print(f"- Unpriced models seen in transcripts: {len(unpriced_tx)}")
        for m, cnt in unpriced_tx.most_common():
            print(f"  - `{m}` ({cnt} occurrences)")
        print(f"- Models missing context window in transcripts: {len(no_ctx_tx)}")
        for m, cnt in no_ctx_tx.most_common():
            print(f"  - `{m}` ({cnt} occurrences)")
        print()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
