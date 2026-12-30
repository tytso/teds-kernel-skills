#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Compile common-plugins/model-catalog/canonical_models.json + overlays/*.json into per-plugin
scripts/model_catalog.json files (schemaVersion 2).

Usage:
  python3 common-plugins/scripts/sync_model_catalog.py          # write all plugin catalogs
  python3 common-plugins/scripts/sync_model_catalog.py --check  # exit 1 if any plugin catalog is out of sync
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CATALOG_DIR = REPO_ROOT / "common-plugins" / "model-catalog"
CANONICAL_PATH = CATALOG_DIR / "canonical_models.json"
OVERLAYS_DIR = CATALOG_DIR / "overlays"

_PRICING_COMPARE_KEYS = (
    "input",
    "cache",
    "cache_write",
    "cache_write_1h",
    "output",
    "fast_multiplier",
    "phases",
    "tiers",
)


def _pricing_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    for key in _PRICING_COMPARE_KEYS:
        if a.get(key) != b.get(key):
            return False
    return True


def _deep_merge_model(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = copy.deepcopy(dict(base))
    for key, val in override.items():
        if key == "channels" and isinstance(val, Mapping):
            channels = dict(merged.get("channels") or {})
            for ch_name, ch_val in val.items():
                if isinstance(ch_val, Mapping):
                    existing = dict(channels.get(ch_name) or {})
                    existing.update(copy.deepcopy(dict(ch_val)))
                    channels[ch_name] = existing
                else:
                    channels[ch_name] = copy.deepcopy(ch_val)
            merged["channels"] = channels
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _resolve_channel_pricing(
    channels: Mapping[str, Any],
    preferred_order: List[str],
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    for ch in preferred_order:
        rate = channels.get(ch)
        if isinstance(rate, Mapping) and rate:
            return ch, copy.deepcopy(dict(rate))
    return None, None


def compile_plugin_catalog(
    canonical: Mapping[str, Any],
    overlay: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compile a single plugin's self-contained schemaVersion 2 model_catalog.json."""
    default_channel = str(overlay["channel"])
    fallback_channels = list(overlay.get("fallback_channels") or [default_channel])
    if default_channel not in fallback_channels:
        fallback_channels.insert(0, default_channel)
    alternate_channels = list(overlay.get("alternate_channels") or [])

    include_families = set(overlay.get("include_families") or [])
    include_models = set(overlay.get("include_models") or [])
    exclude_models = set(overlay.get("exclude_models") or [])
    include_metadata = bool(overlay.get("include_metadata", False))

    canonical_models: Mapping[str, Any] = canonical.get("models") or {}
    overlay_models: Mapping[str, Any] = overlay.get("model_overrides") or {}

    # Preserve canonical ordering first, then append overlay-only models.
    ordered_ids: List[str] = list(canonical_models.keys())
    for mid in overlay_models.keys():
        if mid not in canonical_models:
            ordered_ids.append(mid)

    compiled_models: Dict[str, Dict[str, Any]] = {}
    for mid in ordered_ids:
        if mid in exclude_models:
            continue
        base = canonical_models.get(mid)
        ov = overlay_models.get(mid)
        if base is not None and ov is not None:
            merged = _deep_merge_model(base, ov)
        elif ov is not None:
            merged = copy.deepcopy(dict(ov))
        else:
            merged = copy.deepcopy(dict(base))

        family = merged.get("family")
        if include_families and family not in include_families and mid not in include_models and ov is None:
            continue

        channels = merged.get("channels") or {}
        chosen_channel, pricing = _resolve_channel_pricing(channels, fallback_channels)
        if pricing is None:
            continue

        entry: Dict[str, Any] = {}
        if include_metadata:
            if merged.get("short") is not None:
                entry["short"] = merged["short"]
            if family is not None:
                entry["family"] = family

        if merged.get("max_context_tokens") is not None:
            entry["max_context_tokens"] = int(merged["max_context_tokens"])
        if merged.get("max_output_tokens") is not None:
            entry["max_output_tokens"] = int(merged["max_output_tokens"])
        if merged.get("usable_context_tokens") is not None:
            entry["usable_context_tokens"] = int(merged["usable_context_tokens"])

        entry["pricing"] = pricing

        # Sparse runtime channel overrides: only include alternate channels whose rates differ.
        sparse_alts: Dict[str, Any] = {}
        for alt in alternate_channels:
            if alt == chosen_channel:
                continue
            alt_rate = channels.get(alt)
            if isinstance(alt_rate, Mapping) and alt_rate and not _pricing_equal(pricing, alt_rate):
                sparse_alts[alt] = copy.deepcopy(dict(alt_rate))
        if sparse_alts:
            entry["channel_pricing"] = sparse_alts

        compiled_models[mid] = entry

    # Context prefix fallbacks: start with overlay-specified prefixes (or filter canonical).
    context_prefixes: Dict[str, int] = {}
    raw_prefixes = overlay.get("context_prefixes")
    if isinstance(raw_prefixes, Mapping):
        for prefix, limit in raw_prefixes.items():
            context_prefixes[str(prefix)] = int(limit)
    else:
        for prefix, limit in (canonical.get("context_prefixes") or {}).items():
            context_prefixes[str(prefix)] = int(limit)

    result: Dict[str, Any] = {
        "schemaVersion": 2,
        "catalogVersion": canonical.get("catalogVersion"),
        "updatedAt": canonical.get("updatedAt"),
        "channel": default_channel,
        "currency": canonical.get("currency", "USD"),
        "unit": canonical.get("unit", "usd_per_1m_tokens"),
    }

    sources = overlay.get("sources") or canonical.get("sources")
    if sources:
        result["sources"] = copy.deepcopy(sources)

    result["models"] = compiled_models

    if context_prefixes:
        result["context_prefixes"] = context_prefixes

    usable_prefixes = overlay.get("usable_context_prefixes")
    if isinstance(usable_prefixes, Mapping) and usable_prefixes:
        result["usable_context_prefixes"] = {
            str(k): int(v) for k, v in usable_prefixes.items()
        }

    placeholders = overlay.get("placeholders")
    if isinstance(placeholders, Mapping) and placeholders:
        result["placeholders"] = copy.deepcopy(dict(placeholders))

    return result


def sync_all(check_only: bool = False) -> int:
    canonical = json.loads(CANONICAL_PATH.read_text(encoding="utf-8"))
    overlay_files = sorted(OVERLAYS_DIR.glob("*.json"))
    if not overlay_files:
        print(f"Error: no overlay files found in {OVERLAYS_DIR}", file=sys.stderr)
        return 1

    out_of_sync: List[Path] = []
    for ov_path in overlay_files:
        overlay = json.loads(ov_path.read_text(encoding="utf-8"))
        target_rel = overlay.get("target")
        if not target_rel:
            print(f"Error: overlay {ov_path} missing 'target' field", file=sys.stderr)
            return 1
        target_path = REPO_ROOT / target_rel
        compiled = compile_plugin_catalog(canonical, overlay)
        rendered = json.dumps(compiled, indent=2) + "\n"

        if check_only:
            existing = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
            if existing != rendered:
                out_of_sync.append(target_path)
                print(f"OUT OF SYNC: {target_path.relative_to(REPO_ROOT)}", file=sys.stderr)
            else:
                print(f"OK: {target_path.relative_to(REPO_ROOT)}")
        else:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(rendered, encoding="utf-8")
            print(f"Wrote {target_path.relative_to(REPO_ROOT)} ({len(compiled['models'])} models)")

    if check_only and out_of_sync:
        print(
            "\nRun `python3 common-plugins/scripts/sync_model_catalog.py` to regenerate plugin catalogs.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sync canonical model catalog to plugin catalogs.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify all plugin model_catalog.json files match the canonical source.",
    )
    args = parser.parse_args(argv)
    return sync_all(check_only=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
