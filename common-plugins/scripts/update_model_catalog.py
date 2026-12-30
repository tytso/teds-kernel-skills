#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Update common-plugins/model-catalog/canonical_models.json from authoritative & structured feeds.

Sources (in priority order):
  1. Official vendor Models APIs (context limits only, when API keys are set):
     - Gemini API:    GET https://generativelanguage.googleapis.com/v1beta/models
                      (env: GEMINI_API_KEY)
     - Anthropic API: GET https://api.anthropic.com/v1/models
                      (env: ANTHROPIC_API_KEY)
  2. models.dev structured provider registry (primary pricing + context):
     - https://models.dev/api.json
  3. LiteLLM cost map (secondary cross-check + fallback for tiered/legacy models):
     - https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json

Curated overlays in common-plugins/model-catalog/overlays/*.json are NEVER overwritten.
Any discrepancy between models.dev and LiteLLM, or any upstream change affecting
a model that has a curated overlay, is highlighted in the generated Markdown report
for human PR review against official vendor pricing docs.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CATALOG_DIR = REPO_ROOT / "common-plugins" / "model-catalog"
CANONICAL_PATH = CATALOG_DIR / "canonical_models.json"
OVERLAYS_DIR = CATALOG_DIR / "overlays"

MODELS_DEV_URL = "https://models.dev/api.json"
LITELLM_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000"
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models?limit=100"

# Mapping from models.dev provider key -> (our billing channel, our family)
MODELS_DEV_PROVIDERS: Tuple[Tuple[str, str, str], ...] = (
    ("anthropic", "anthropic_direct", "Claude"),
    ("google-vertex-anthropic", "google_vertex", "Claude"),
    ("amazon-bedrock", "aws_bedrock", "Claude"),
    ("openai", "openai_direct", "GPT"),
    ("google", "google_gemini", "Gemini"),
    ("google-vertex", "google_vertex", "Gemini"),
)

OFFICIAL_DOC_LINKS = (
    "- Anthropic Pricing: https://platform.claude.com/docs/en/about-claude/pricing",
    "- Anthropic Context Windows: https://platform.claude.com/docs/en/build-with-claude/context-windows",
    "- OpenAI Pricing: https://platform.openai.com/docs/pricing",
    "- OpenAI Models: https://platform.openai.com/docs/models",
    "- Google Gemini API Pricing: https://ai.google.dev/gemini-api/docs/pricing",
    "- Google Vertex AI Pricing: https://cloud.google.com/vertex-ai/pricing",
)


def _fetch_json(url: str, headers: Optional[Mapping[str, str]] = None, timeout: int = 30) -> Any:
    req_headers = {"User-Agent": "teds-kernel-skills-model-catalog-updater/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _round_rate(val: float) -> float:
    return round(float(val), 6)


def _positive_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        return None
    return val


def _nonneg_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if f < 0.0:
        return None
    return _round_rate(f)


def fetch_official_gemini_limits(api_key: str) -> Dict[str, Dict[str, int]]:
    """Fetch authoritative inputTokenLimit/outputTokenLimit from Gemini /v1beta/models."""
    url = f"{GEMINI_MODELS_URL}&key={api_key}"
    payload = _fetch_json(url)
    out: Dict[str, Dict[str, int]] = {}
    for item in payload.get("models") or []:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip().lower()
        if name.startswith("models/"):
            name = name[len("models/") :]
        if not name:
            continue
        entry: Dict[str, int] = {}
        inp = _positive_int(item.get("inputTokenLimit"))
        outp = _positive_int(item.get("outputTokenLimit"))
        if inp:
            entry["max_context_tokens"] = inp
        if outp:
            entry["max_output_tokens"] = outp
        if entry:
            out[name] = entry
    return out


def fetch_official_anthropic_limits(api_key: str) -> Dict[str, Dict[str, int]]:
    """Fetch authoritative max_input_tokens/max_tokens from Anthropic /v1/models."""
    payload = _fetch_json(
        ANTHROPIC_MODELS_URL,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
    )
    out: Dict[str, Dict[str, int]] = {}
    for item in payload.get("data") or []:
        if not isinstance(item, Mapping):
            continue
        mid = str(item.get("id") or "").strip().lower()
        if not mid:
            continue
        entry: Dict[str, int] = {}
        inp = _positive_int(item.get("max_input_tokens"))
        outp = _positive_int(item.get("max_tokens"))
        if inp:
            entry["max_context_tokens"] = inp
        if outp:
            entry["max_output_tokens"] = outp
        if entry:
            out[mid] = entry
    return out


def parse_models_dev(payload: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Parse models.dev/api.json into {model_id: {family, max_context_tokens, max_output_tokens, channels}}."""
    parsed: Dict[str, Dict[str, Any]] = {}
    for provider_key, channel_name, family in MODELS_DEV_PROVIDERS:
        prov = payload.get(provider_key)
        if not isinstance(prov, Mapping):
            continue
        models = prov.get("models")
        if not isinstance(models, Mapping):
            continue
        for raw_id, spec in models.items():
            if not isinstance(raw_id, str) or not isinstance(spec, Mapping):
                continue
            mid = raw_id.strip().lower().rsplit("/", 1)[-1]
            # Filter bedrock to Claude only
            if provider_key == "amazon-bedrock" and "claude" not in mid:
                continue
            if provider_key == "google-vertex" and not mid.startswith("gemini"):
                continue

            entry = parsed.setdefault(mid, {"family": family, "channels": {}})
            limit = spec.get("limit")
            if isinstance(limit, Mapping):
                ctx = _positive_int(limit.get("context"))
                out_lim = _positive_int(limit.get("output"))
                if ctx and "max_context_tokens" not in entry:
                    entry["max_context_tokens"] = ctx
                if out_lim and "max_output_tokens" not in entry:
                    entry["max_output_tokens"] = out_lim

            cost = spec.get("cost")
            if isinstance(cost, Mapping):
                inp = _nonneg_float(cost.get("input"))
                outp = _nonneg_float(cost.get("output"))
                if inp is not None and outp is not None and (inp > 0 or outp > 0):
                    ch_rate: Dict[str, Any] = {"input": inp}
                    cache_read = _nonneg_float(cost.get("cache_read"))
                    ch_rate["cache"] = cache_read if cache_read is not None else inp
                    cache_write = _nonneg_float(cost.get("cache_write"))
                    if cache_write is not None:
                        ch_rate["cache_write"] = cache_write
                    ch_rate["output"] = outp
                    entry["channels"][channel_name] = ch_rate
    return parsed


def parse_litellm(payload: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Parse LiteLLM model_prices_and_context_window.json into {model_id: {max_context_tokens, max_output_tokens, channels}}."""
    parsed: Dict[str, Dict[str, Any]] = {}
    for raw_key, spec in payload.items():
        if not isinstance(raw_key, str) or not isinstance(spec, Mapping):
            continue
        if raw_key == "sample_spec":
            continue
        key = raw_key.strip().lower()
        provider = str(spec.get("litellm_provider") or "").strip().lower()

        channel: Optional[str] = None
        if "/" in key:
            prefix, mid = key.split("/", 1)
            if prefix in ("anthropic",):
                channel = "anthropic_direct"
            elif prefix in ("openai",):
                channel = "openai_direct"
            elif prefix in ("gemini", "google"):
                channel = "google_gemini"
            elif prefix in ("vertex_ai", "vertex_ai-anthropic_models"):
                channel = "google_vertex"
            elif prefix in ("bedrock",):
                channel = "aws_bedrock"
            else:
                continue
        else:
            mid = key
            if provider == "anthropic":
                channel = "anthropic_direct"
            elif provider == "openai":
                channel = "openai_direct"
            elif provider in ("gemini", "google"):
                channel = "google_gemini"
            else:
                continue

        entry = parsed.setdefault(mid, {"channels": {}})
        max_in = _positive_int(spec.get("max_input_tokens"))
        max_out = _positive_int(spec.get("max_output_tokens"))
        max_tok = _positive_int(spec.get("max_tokens"))
        # For OpenAI reasoning/GPT-5+ models, LiteLLM records max_input_tokens as the
        # usable input window (total_context - max_output_tokens, e.g. 272k + 128k = 400k
        # or 922k + 128k = 1.05M), whereas models.dev records total context. Reconstruct
        # total context when OpenAI max_input_tokens + max_output_tokens yields a standard
        # total window, while preserving max_input_tokens as usable_context_tokens.
        if (
            channel == "openai_direct"
            and max_in
            and max_out
            and (mid.startswith("gpt-5") or mid.startswith("gpt-6"))
            and max_in % 10_000 != 0
            and (max_in + max_out) % 10_000 == 0
        ):
            ctx = max_in + max_out
            entry.setdefault("usable_context_tokens", max_in)
        else:
            ctx = max_in or max_tok
        if ctx and "max_context_tokens" not in entry:
            entry["max_context_tokens"] = ctx
        if max_out and "max_output_tokens" not in entry:
            entry["max_output_tokens"] = max_out

        raw_in = spec.get("input_cost_per_token")
        raw_out = spec.get("output_cost_per_token")
        if isinstance(raw_in, (int, float)) and isinstance(raw_out, (int, float)):
            inp = _round_rate(raw_in * 1_000_000)
            outp = _round_rate(raw_out * 1_000_000)
            if inp > 0 or outp > 0:
                ch_rate: Dict[str, Any] = {"input": inp}
                raw_cr = spec.get("cache_read_input_token_cost")
                ch_rate["cache"] = _round_rate(raw_cr * 1_000_000) if isinstance(raw_cr, (int, float)) else inp
                raw_cw = spec.get("cache_creation_input_token_cost")
                if isinstance(raw_cw, (int, float)):
                    ch_rate["cache_write"] = _round_rate(raw_cw * 1_000_000)
                ch_rate["output"] = outp
                entry["channels"][channel] = ch_rate
    return parsed


def _load_overlay_model_ids() -> Dict[str, List[str]]:
    """Return {model_id: [overlay_name, ...]} for models touched by curated overlays."""
    out: Dict[str, List[str]] = {}
    for ov_path in sorted(OVERLAYS_DIR.glob("*.json")):
        ov = json.loads(ov_path.read_text(encoding="utf-8"))
        for mid in (ov.get("model_overrides") or {}).keys():
            out.setdefault(mid, []).append(ov_path.stem)
    return out


def reconcile_catalog(
    canonical: Mapping[str, Any],
    models_dev: Mapping[str, Dict[str, Any]],
    litellm: Mapping[str, Dict[str, Any]],
    official_limits: Mapping[str, Dict[str, int]],
    overlay_models: Mapping[str, List[str]],
    add_new: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, List[str]]]:
    """Merge upstream feeds into a copy of canonical_models.json and return (updated, report_sections)."""
    updated = copy.deepcopy(dict(canonical))
    models: Dict[str, Dict[str, Any]] = updated.setdefault("models", {})

    report: Dict[str, List[str]] = {
        "pricing_changes": [],
        "context_changes": [],
        "new_models": [],
        "discrepancies": [],
        "overlay_alerts": [],
    }

    target_ids = list(models.keys())
    if add_new:
        for mid in sorted(models_dev.keys()):
            if mid not in models:
                target_ids.append(mid)

    for mid in target_ids:
        is_new = mid not in models
        md = models_dev.get(mid) or {}
        ll = litellm.get(mid) or {}
        off = official_limits.get(mid) or {}

        if is_new:
            if not md.get("channels"):
                continue
            new_entry: Dict[str, Any] = {
                "family": md.get("family", "Unknown"),
                "channels": copy.deepcopy(md["channels"]),
            }
            ctx = off.get("max_context_tokens") or md.get("max_context_tokens") or ll.get("max_context_tokens")
            out_lim = off.get("max_output_tokens") or md.get("max_output_tokens") or ll.get("max_output_tokens")
            if ctx:
                new_entry["max_context_tokens"] = ctx
            if out_lim:
                new_entry["max_output_tokens"] = out_lim
            models[mid] = new_entry
            report["new_models"].append(
                f"`{mid}` ({new_entry['family']}, ctx={ctx or 'unknown'}, channels={', '.join(sorted(new_entry['channels']))})"
            )
            continue

        cur = models[mid]

        # 1. Context window reconciliation (official API > models.dev > litellm)
        new_ctx = off.get("max_context_tokens") or md.get("max_context_tokens") or ll.get("max_context_tokens")
        if new_ctx and new_ctx != cur.get("max_context_tokens"):
            old_ctx = cur.get("max_context_tokens")
            src = "official API" if off.get("max_context_tokens") else ("models.dev" if md.get("max_context_tokens") else "LiteLLM")
            cur["max_context_tokens"] = new_ctx
            report["context_changes"].append(f"`{mid}`: {old_ctx} -> {new_ctx} (source: {src})")
            if mid in overlay_models:
                report["overlay_alerts"].append(
                    f"`{mid}` context changed ({old_ctx} -> {new_ctx}); review overlay(s): {', '.join(overlay_models[mid])}"
                )

        new_out = off.get("max_output_tokens") or md.get("max_output_tokens") or ll.get("max_output_tokens")
        if new_out and new_out != cur.get("max_output_tokens"):
            cur["max_output_tokens"] = new_out

        # Cross-check context discrepancy between models.dev and LiteLLM
        md_ctx = md.get("max_context_tokens")
        ll_ctx = ll.get("max_context_tokens")
        if md_ctx and ll_ctx and md_ctx != ll_ctx and not off.get("max_context_tokens"):
            report["discrepancies"].append(
                f"`{mid}` max_context_tokens: models.dev={md_ctx} vs LiteLLM={ll_ctx}"
            )

        # 2. Pricing reconciliation per channel
        cur_channels = cur.setdefault("channels", {})
        all_channels = set(cur_channels.keys()) | set((md.get("channels") or {}).keys())
        for ch in sorted(all_channels):
            md_rate = (md.get("channels") or {}).get(ch)
            ll_rate = (ll.get("channels") or {}).get(ch)
            upstream = md_rate or ll_rate
            if not upstream:
                continue

            # Cross-check discrepancy between models.dev and LiteLLM
            if md_rate and ll_rate:
                for field in ("input", "output", "cache"):
                    if field in md_rate and field in ll_rate and md_rate[field] != ll_rate[field]:
                        report["discrepancies"].append(
                            f"`{mid}` [{ch}] `{field}`: models.dev={md_rate[field]} vs LiteLLM={ll_rate[field]}"
                        )

            existing = cur_channels.get(ch)
            if existing is None:
                # Only add alternate channels (vertex/bedrock) if they differ from direct
                direct_ch = next((c for c in ("anthropic_direct", "openai_direct", "google_gemini") if c in cur_channels), None)
                if direct_ch and cur_channels[direct_ch].get("input") == upstream.get("input") and cur_channels[direct_ch].get("output") == upstream.get("output"):
                    continue
                cur_channels[ch] = copy.deepcopy(upstream)
                report["pricing_changes"].append(
                    f"`{mid}` [{ch}]: added (in={upstream['input']}, cache={upstream['cache']}, out={upstream['output']})"
                )
            else:
                changed_fields = []
                for field in ("input", "cache", "cache_write", "output"):
                    if field in upstream and upstream[field] != existing.get(field):
                        changed_fields.append(f"{field}: {existing.get(field)} -> {upstream[field]}")
                        existing[field] = upstream[field]
                if changed_fields:
                    report["pricing_changes"].append(f"`{mid}` [{ch}]: " + ", ".join(changed_fields))
                    if mid in overlay_models:
                        report["overlay_alerts"].append(
                            f"`{mid}` [{ch}] pricing changed; review overlay(s): {', '.join(overlay_models[mid])}"
                        )

    has_changes = any(report[k] for k in ("pricing_changes", "context_changes", "new_models"))
    if has_changes:
        now = datetime.now(timezone.utc)
        updated["updatedAt"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        today_prefix = now.strftime("%Y.%m.%d.")
        old_ver = str(canonical.get("catalogVersion") or "")
        if old_ver.startswith(today_prefix):
            try:
                seq = int(old_ver.split(".")[-1]) + 1
            except ValueError:
                seq = 1
        else:
            seq = 1
        updated["catalogVersion"] = f"{today_prefix}{seq}"

    return updated, report


def format_report_markdown(report: Mapping[str, List[str]], catalog_version: Optional[str]) -> str:
    lines = [
        "# Model Catalog Update Report",
        "",
        f"Proposed `catalogVersion`: `{catalog_version}`",
        "",
    ]
    sections = (
        ("Pricing Changes", "pricing_changes"),
        ("Context Window Changes", "context_changes"),
        ("New Models Added", "new_models"),
        ("Curated Overlay Review Alerts", "overlay_alerts"),
        ("Upstream Feed Discrepancies (models.dev vs LiteLLM)", "discrepancies"),
    )
    for title, key in sections:
        items = report.get(key) or []
        lines.append(f"## {title} ({len(items)})")
        if items:
            for item in items:
                lines.append(f"- {item}")
        else:
            lines.append("- None")
        lines.append("")

    lines.append("## Official Vendor Documentation (Spot-Check Links)")
    lines.extend(OFFICIAL_DOC_LINKS)
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Update canonical_models.json from authoritative/structured feeds.")
    parser.add_argument("--dry-run", action="store_true", help="Print report without writing files.")
    parser.add_argument("--add-new", action="store_true", help="Also add newly discovered models from models.dev.")
    parser.add_argument("--sync", action="store_true", help="Run sync_model_catalog.py after updating.")
    parser.add_argument("--report-file", help="Optional path to write the Markdown PR report.")
    args = parser.parse_args(argv)

    canonical = json.loads(CANONICAL_PATH.read_text(encoding="utf-8"))
    overlay_models = _load_overlay_model_ids()

    models_dev: Dict[str, Dict[str, Any]] = {}
    litellm: Dict[str, Dict[str, Any]] = {}
    official_limits: Dict[str, Dict[str, int]] = {}

    try:
        models_dev = parse_models_dev(_fetch_json(MODELS_DEV_URL))
        print(f"Fetched models.dev: {len(models_dev)} models", file=sys.stderr)
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        print(f"Warning: failed to fetch models.dev: {exc}", file=sys.stderr)

    try:
        litellm = parse_litellm(_fetch_json(LITELLM_URL))
        print(f"Fetched LiteLLM: {len(litellm)} models", file=sys.stderr)
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        print(f"Warning: failed to fetch LiteLLM: {exc}", file=sys.stderr)

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        try:
            g_limits = fetch_official_gemini_limits(gemini_key)
            official_limits.update(g_limits)
            print(f"Fetched Gemini /v1beta/models: {len(g_limits)} models", file=sys.stderr)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            print(f"Warning: failed to fetch Gemini models API: {exc}", file=sys.stderr)

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if anthropic_key:
        try:
            a_limits = fetch_official_anthropic_limits(anthropic_key)
            official_limits.update(a_limits)
            print(f"Fetched Anthropic /v1/models: {len(a_limits)} models", file=sys.stderr)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            print(f"Warning: failed to fetch Anthropic models API: {exc}", file=sys.stderr)

    if not models_dev and not litellm and not official_limits:
        print("Error: no upstream feeds could be fetched.", file=sys.stderr)
        return 1

    updated, report = reconcile_catalog(
        canonical,
        models_dev=models_dev,
        litellm=litellm,
        official_limits=official_limits,
        overlay_models=overlay_models,
        add_new=args.add_new,
    )
    md_report = format_report_markdown(report, updated.get("catalogVersion"))

    if args.report_file:
        Path(args.report_file).write_text(md_report, encoding="utf-8")

    if args.dry_run:
        print(md_report)
        return 0

    CANONICAL_PATH.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    print(md_report)

    if args.sync:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import sync_model_catalog  # noqa: E402

        return sync_model_catalog.sync_all(check_only=False)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
