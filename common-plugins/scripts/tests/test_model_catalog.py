#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Tests for model-catalog sync, upstream reconciliation, and cross-plugin catalog loading."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "common-plugins" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sync_model_catalog  # noqa: E402
import update_model_catalog  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestSyncAndUpdateCatalog(unittest.TestCase):
    def test_sync_check_passes_on_repo(self) -> None:
        self.assertEqual(sync_model_catalog.sync_all(check_only=True), 0)

    def test_sparse_channel_pricing_omits_identical_and_keeps_differences(self) -> None:
        canonical = {
            "schemaVersion": 2,
            "catalogVersion": "2026.12.24.1",
            "updatedAt": "2026-12-24T00:00:00Z",
            "currency": "USD",
            "unit": "usd_per_1m_tokens",
            "models": {
                "claude-test": {
                    "family": "Claude",
                    "max_context_tokens": 1000000,
                    "channels": {
                        "anthropic_direct": {"input": 5.0, "cache": 0.5, "output": 25.0},
                        "google_vertex": {"input": 5.0, "cache": 0.5, "output": 25.0},
                        "aws_bedrock": {"input": 5.5, "cache": 0.55, "output": 27.5},
                    },
                }
            },
        }
        overlay = {
            "target": "dummy.json",
            "channel": "anthropic_direct",
            "fallback_channels": ["anthropic_direct"],
            "alternate_channels": ["google_vertex", "aws_bedrock"],
            "include_families": ["Claude"],
        }
        compiled = sync_model_catalog.compile_plugin_catalog(canonical, overlay)
        entry = compiled["models"]["claude-test"]
        self.assertEqual(entry["max_context_tokens"], 1000000)
        self.assertEqual(entry["pricing"]["input"], 5.0)
        # google_vertex is identical so omitted; aws_bedrock differs so included
        self.assertNotIn("google_vertex", entry.get("channel_pricing", {}))
        self.assertEqual(entry["channel_pricing"]["aws_bedrock"]["input"], 5.5)

    def test_reconcile_prefers_official_limits_and_flags_discrepancies(self) -> None:
        canonical = {
            "schemaVersion": 2,
            "catalogVersion": "2026.12.24.1",
            "updatedAt": "2026-12-24T00:00:00Z",
            "models": {
                "claude-opus-4-6": {
                    "family": "Claude",
                    "max_context_tokens": 200000,
                    "channels": {
                        "anthropic_direct": {"input": 5.0, "cache": 0.5, "output": 25.0}
                    },
                }
            },
        }
        models_dev = update_model_catalog.parse_models_dev(
            {
                "anthropic": {
                    "models": {
                        "claude-opus-4-6": {
                            "limit": {"context": 500000, "output": 32000},
                            "cost": {"input": 4.0, "cache_read": 0.4, "output": 20.0},
                        }
                    }
                }
            }
        )
        litellm = update_model_catalog.parse_litellm(
            {
                "anthropic/claude-opus-4-6": {
                    "litellm_provider": "anthropic",
                    "max_input_tokens": 500000,
                    "input_cost_per_token": 5.0 / 1_000_000,
                    "cache_read_input_token_cost": 0.5 / 1_000_000,
                    "output_cost_per_token": 25.0 / 1_000_000,
                }
            }
        )
        official = {"claude-opus-4-6": {"max_context_tokens": 1000000, "max_output_tokens": 64000}}

        updated, report = update_model_catalog.reconcile_catalog(
            canonical,
            models_dev=models_dev,
            litellm=litellm,
            official_limits=official,
            overlay_models={"claude-opus-4-6": ["antigravity"]},
        )
        m = updated["models"]["claude-opus-4-6"]
        self.assertEqual(m["max_context_tokens"], 1000000)
        self.assertEqual(m["max_output_tokens"], 64000)
        self.assertEqual(m["channels"]["anthropic_direct"]["input"], 4.0)
        self.assertTrue(any("models.dev=4.0 vs LiteLLM=5.0" in d for d in report["discrepancies"]))
        self.assertTrue(any("antigravity" in a for a in report["overlay_alerts"]))


class TestCrossPluginModelCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.agy = _load_module(
            "agy_token_usage_test_mod",
            REPO_ROOT / "agy-plugins/token-usage/scripts/token_usage.py",
        )
        cls.claude = _load_module(
            "claude_token_usage_test_mod",
            REPO_ROOT / "claude-plugins/token-usage/scripts/token_usage.py",
        )
        cls.codex = _load_module(
            "codex_token_usage_test_mod",
            REPO_ROOT / "codex-plugins/token-usage/scripts/token_usage.py",
        )

    def test_context_limits_resolved_from_model_catalog(self) -> None:
        # Antigravity resolves canonical 400k for gpt-5 and 1M for claude-opus-4-6
        self.assertEqual(self.agy.resolve_model_max_context("gpt-5"), (400_000, "model_catalog"))
        self.assertEqual(self.agy.resolve_model_max_context("claude-opus-4-6"), (1_000_000, "model_catalog"))
        self.assertEqual(self.agy.resolve_model_max_context("MODEL_PLACEHOLDER_M535"), (1_048_576, "model_catalog"))

        # Claude resolves 1M for opus-4-6 and 200k for opus-4-5
        self.assertEqual(self.claude.resolve_model_max_context("claude-opus-4-6"), (1_000_000, "model_catalog"))
        self.assertEqual(self.claude.resolve_model_max_context("claude-opus-4-5"), (200_000, "model_catalog"))

        # Codex prefers usable_context_tokens (272k for gpt-5, 922k for gpt-5.4/6) while keeping 1047576 for gpt-4.1
        self.assertEqual(self.codex.resolve_model_max_context("gpt-5"), (272_000, "model_catalog"))
        self.assertEqual(self.codex.resolve_model_max_context("gpt-5.4"), (922_000, "model_catalog"))
        self.assertEqual(self.codex.resolve_model_max_context("gpt-6.3-astra"), (922_000, "model_catalog"))
        self.assertEqual(self.codex.resolve_model_max_context("gpt-4.1"), (1_047_576, "model_catalog"))

    def test_agy_sparse_billing_channel_selection(self) -> None:
        # claude-opus-5-5 in agy defaults to google_antigravity (cache_write defaults to input=4.0),
        # while anthropic_direct has cache_write=5.0.
        default_rate, _ = self.agy.resolve_model_pricing("claude-opus-5-5")
        direct_rate, _ = self.agy.resolve_model_pricing(
            "claude-opus-5-5", billing_channel="anthropic_direct"
        )
        assert default_rate is not None and direct_rate is not None
        self.assertEqual(default_rate["cache_write"], 4.0)
        self.assertEqual(direct_rate["cache_write"], 5.0)

    def test_parse_litellm_reconstructs_openai_total_context(self) -> None:
        parsed = update_model_catalog.parse_litellm(
            {
                "gpt-5": {
                    "litellm_provider": "openai",
                    "max_input_tokens": 272000,
                    "max_output_tokens": 128000,
                    "input_cost_per_token": 1.25 / 1_000_000,
                    "output_cost_per_token": 10.0 / 1_000_000,
                },
                "gpt-6.3-astra": {
                    "litellm_provider": "openai",
                    "max_input_tokens": 922000,
                    "max_output_tokens": 128000,
                    "input_cost_per_token": 8.0 / 1_000_000,
                    "output_cost_per_token": 40.0 / 1_000_000,
                },
            }
        )
        self.assertEqual(parsed["gpt-5"]["max_context_tokens"], 400000)
        self.assertEqual(parsed["gpt-5"]["usable_context_tokens"], 272000)
        self.assertEqual(parsed["gpt-6.3-astra"]["max_context_tokens"], 1050000)
        self.assertEqual(parsed["gpt-6.3-astra"]["usable_context_tokens"], 922000)

    def test_v1_pricing_file_backward_compatibility(self) -> None:
        v1_payload = {
            "schemaVersion": 1,
            "catalogVersion": "custom.v1",
            "pricing": {
                "custom-test-model": {
                    "input": 1.25,
                    "cache": 0.125,
                    "output": 5.0,
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "v1_pricing.json"
            p.write_text(json.dumps(v1_payload), encoding="utf-8")
            for mod in (self.agy, self.claude, self.codex):
                cat = mod.load_pricing_catalog(pricing_file=str(p))
                rate, src = mod.resolve_model_pricing("custom-test-model", pricing_catalog=cat)
                assert rate is not None
                self.assertEqual(rate["input"], 1.25)
                self.assertEqual(src, "pricing_file")
                self.assertEqual(cat["catalog_version"], "custom.v1")

    def test_antigravity_placeholders_and_phases_integrity(self) -> None:
        overlay = json.loads(
            (REPO_ROOT / "common-plugins/model-catalog/overlays/antigravity.json").read_text(encoding="utf-8")
        )
        cat = self.agy.load_pricing_catalog()

        # Every placeholder must resolve to both a valid price and a context window.
        for ph_id, spec in (overlay.get("placeholders") or {}).items():
            rate, _ = self.agy.resolve_model_pricing(ph_id, pricing_catalog=cat)
            self.assertIsNotNone(rate, f"Placeholder {ph_id} ({spec}) did not resolve to a price")
            ctx, _ = self.agy.resolve_model_max_context(ph_id, pricing_catalog=cat)
            self.assertIsNotNone(ctx, f"Placeholder {ph_id} ({spec}) did not resolve to a context limit")

        # Every phase in antigravity.json must parse cleanly with valid ordering.
        for mid, entry in (overlay.get("model_overrides") or {}).items():
            for ch_name, ch_val in (entry.get("channels") or {}).items():
                phases = ch_val.get("phases") or []
                for ph in phases:
                    norm = self.agy._normalize_pricing_phase(ph)
                    self.assertIsNotNone(
                        norm, f"Invalid phase in antigravity.json for {mid} [{ch_name}]: {ph}"
                    )


if __name__ == "__main__":
    unittest.main()
