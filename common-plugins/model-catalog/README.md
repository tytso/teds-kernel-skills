# Model Catalog Maintenance Guide

This directory is the **single source of truth** for model pricing (USD per 1M tokens) and context window limits across all `token-usage` plugins in this repository:

- `agy-plugins/token-usage/scripts/model_catalog.json` (mirrored to `tytso/agy-token-usage`)
- `claude-plugins/token-usage/scripts/model_catalog.json` (mirrored to `tytso/claude-token-usage`)
- `codex-plugins/token-usage/scripts/model_catalog.json` (mirrored to `tytso/codex-token-usage`)

Because each plugin is distributed standalone via `git subtree split`, every plugin keeps its own compiled, self-contained `scripts/model_catalog.json`. **Never edit a plugin's `scripts/model_catalog.json` directly**—edit the canonical catalog or an overlay here, then run `common-plugins/scripts/sync_model_catalog.py`.

---

## Architecture

| Path | Purpose |
| :--- | :--- |
| `common-plugins/model-catalog/canonical_models.json` | Canonical specs for public models: `max_context_tokens`, `max_output_tokens`, `context_prefixes`, and per-channel pricing (`anthropic_direct`, `openai_direct`, `google_gemini`, `google_vertex`, `aws_bedrock`). Updated by `common-plugins/scripts/update_model_catalog.py` or manual edits. |
| `common-plugins/model-catalog/overlays/antigravity.json` | Antigravity-specific models/codenames, Google-billed third-party rates (`google_antigravity`), historical `phases`, and `MODEL_PLACEHOLDER_M*` mappings. **Never overwritten by automation.** |
| `common-plugins/model-catalog/overlays/claude.json` | Claude Code target configuration (`anthropic_direct` default channel + sparse `google_vertex`/`aws_bedrock` runtime overrides when rates differ). |
| `common-plugins/model-catalog/overlays/codex.json` | Codex target configuration (`openai_direct` default channel + `usable_context_tokens` / `usable_context_prefixes` where Codex's usable input window differs from OpenAI's total context window). |
| `common-plugins/scripts/update_model_catalog.py` | Pulls upstream pricing & context limits from `models.dev/api.json` (primary), LiteLLM's `model_prices_and_context_window.json` (cross-check), and optional official Gemini/Anthropic `/models` APIs. |
| `common-plugins/scripts/sync_model_catalog.py` | Deterministically compiles `canonical_models.json` + `overlays/*.json` into each plugin's `scripts/model_catalog.json`. Supports `--check` for CI drift verification. |

---

## Recommended Update Procedure

### Option A: Automated Weekly PR (Recommended for Routine Updates)

The [Update Model Catalog](../../.github/workflows/update-model-catalog.yaml) GitHub Action runs every Monday at 06:00 UTC (or on demand via **Actions → Update Model Catalog → Run workflow**).

> [!IMPORTANT]
> **One-time repository setting:** Because the workflow opens pull requests using the default `GITHUB_TOKEN`, **Settings → Actions → General → Workflow permissions → Allow GitHub Actions to create and approve pull requests** must be enabled on the repository (keep the default token permission set to **Read repository contents and packages permissions**).

1. Wait for the scheduled PR (or trigger it manually via `workflow_dispatch`; check **add_new** if you also want newly published models from `models.dev` added).
2. Review the PR description's **Model Catalog Update Report**:
   - **Pricing Changes / Context Window Changes**: Spot-check against the official vendor pricing/model links listed at the bottom of the report.
   - **Upstream Feed Discrepancies (`models.dev` vs LiteLLM)**: Resolve any flagged disagreement by checking the official vendor doc and adjusting `common-plugins/model-catalog/canonical_models.json` on the PR branch if needed.
   - **Curated Overlay Review Alerts**: If a model with an overlay in `overlays/antigravity.json`, `overlays/claude.json`, or `overlays/codex.json` changed upstream, decide whether the overlay should be updated to match (e.g., updating `usable_context_tokens` in `codex.json` or Google-billed rates in `antigravity.json`).
3. If you made manual edits on the PR branch, re-run `python3 common-plugins/scripts/sync_model_catalog.py` and push.
4. Confirm tests are green before merging to `main`: [Update Model Catalog](../../.github/workflows/update-model-catalog.yaml) already runs `sync_model_catalog.py --check` and all plugin unit tests prior to opening the PR (GitHub does not auto-trigger `on: pull_request` workflows for PRs created with `GITHUB_TOKEN`). If you pushed manual edits in step 3, confirm [Check Model Catalog & Plugin Tests](../../.github/workflows/check-model-catalog.yaml) is green as well.
5. Merging to `main` automatically triggers [Mirror token-usage Plugins](../../.github/workflows/mirror-token-usage.yaml), which pushes each updated plugin subtree to its standalone GitHub repository.

> [!TIP]
> Configure `GEMINI_API_KEY` and/or `ANTHROPIC_API_KEY` as GitHub repository secrets so the weekly workflow can query Google's `/v1beta/models` and Anthropic's `/v1/models` endpoints directly as the highest-authority source for `max_context_tokens` and `max_output_tokens`.

---

### Option B: Manual / Local Update Procedure

Use this when adding a brand-new model on launch day, updating Antigravity placeholders/codenames, or adjusting a curated overlay.

#### 1. Preview upstream changes (optional)
```bash
# Optionally export official API keys for authoritative context limits:
# export GEMINI_API_KEY=...
# export ANTHROPIC_API_KEY=...

python3 common-plugins/scripts/update_model_catalog.py --dry-run
```
Pass `--add-new` if you also want to preview newly discovered models from `models.dev`.

#### 2. Apply upstream updates and/or edit files manually
- To apply upstream updates to `canonical_models.json` and sync all plugins:
  ```bash
  python3 common-plugins/scripts/update_model_catalog.py --sync
  ```
- For manual edits:
  - Edit `common-plugins/model-catalog/canonical_models.json` for public models, canonical `max_context_tokens`, or direct/Vertex/Bedrock pricing.
  - Edit `common-plugins/model-catalog/overlays/antigravity.json` for Antigravity codenames, Google-billed third-party rates, historical `phases`, or `MODEL_PLACEHOLDER_M*` mappings.
  - Edit `common-plugins/model-catalog/overlays/codex.json` for Codex `usable_context_tokens` overrides.
  - Bump `catalogVersion` (format `YYYY.MM.DD.N`) and `updatedAt` in `common-plugins/model-catalog/canonical_models.json` whenever pricing changes so each plugin's SQLite history index automatically invalidates cached cost calculations.

#### 3. Compile all plugin catalogs & verify zero drift
```bash
python3 common-plugins/scripts/sync_model_catalog.py
python3 common-plugins/scripts/sync_model_catalog.py --check
```

#### 4. Run all test suites
```bash
python3 -m unittest discover -s common-plugins/scripts/tests -v
python3 -m unittest discover -s agy-plugins/token-usage/tests -v
python3 -m unittest discover -s claude-plugins/token-usage/tests -v
python3 -m unittest discover -s codex-plugins/token-usage/tests -v
```

#### 5. Commit and push to `main`
```bash
git diff --stat
git add common-plugins/model-catalog/ agy-plugins/token-usage/scripts/model_catalog.json \
        claude-plugins/token-usage/scripts/model_catalog.json \
        codex-plugins/token-usage/scripts/model_catalog.json
git commit -m "model-catalog: update pricing and context limits"
git push origin main
```
Pushing to `main` automatically runs:
1. `check-model-catalog.yaml` (verifies `sync_model_catalog.py --check` + all unit tests).
2. `mirror-token-usage.yaml` (runs `git subtree split` and force-pushes updated plugin trees to `tytso/agy-token-usage`, `tytso/claude-token-usage`, and `tytso/codex-token-usage`).

#### 6. Update locally installed plugins
After the mirror workflow finishes, users update their installed plugins via each tool's plugin manager (e.g. `agy plugin update` or reinstalling/pulling the mirrored repo). Each plugin's `history_index.py` detects the bumped `catalogVersion` on the next run and refreshes cached cost totals automatically.

---

## Maintaining `overlays/antigravity.json`

`common-plugins/model-catalog/overlays/antigravity.json` is intentionally never overwritten by `common-plugins/scripts/update_model_catalog.py` because it stores Antigravity-specific data that public feeds do not have (or would clobber):

1. **Placeholders (`MODEL_PLACEHOLDER_M*`) & internal codenames (`gemini-4-*`, `orchestrator-*`)**:
   - In normal use, any new unmapped model or placeholder surfaces as unpriced (`+` suffix on total cost).
   - Periodically run the local audit script to scan your Antigravity transcripts and verify overlay health:
     ```bash
     python3 common-plugins/scripts/audit_antigravity_overlay.py
     # Or skip local transcript scanning (CI-safe):
     python3 common-plugins/scripts/audit_antigravity_overlay.py --no-transcripts
     ```
   - Check Antigravity release notes / docs (or the `antigravity-guide` skill) for the new model's label, context limit, and PAYG rate, add it to `overlays/antigravity.json`, then run `python3 common-plugins/scripts/sync_model_catalog.py`.

2. **Google-billed third-party overrides (e.g., Claude models billed via Antigravity)**:
   - Whenever `common-plugins/scripts/update_model_catalog.py` detects an upstream rate or context change for a canonical model that also appears in `overlays/antigravity.json`, it emits a **Curated Overlay Review Alert** in the PR report.
   - Spot-check Antigravity's PAYG pricing table to decide whether `google_antigravity` should be updated. If an override ever becomes identical to the canonical direct rate, remove it from `overlays/antigravity.json` (`sync_model_catalog.py` falls back automatically).

3. **Historical price `phases`**:
   - Never overwrite a past rate in place if a model's price changes—close the existing phase with `"until": "<effective-ISO-UTC>"` and append a new phase with `"from": "<effective-ISO-UTC>"` so historical cost reports and leaderboards stay accurate.

4. **Automated CI validation**:
   - `common-plugins/scripts/tests/test_model_catalog.py` (`test_antigravity_placeholders_and_phases_integrity`) runs in CI on every PR and verifies that every `MODEL_PLACEHOLDER_*` resolves to both a valid price and a valid context window, and that every `phases` entry has valid ordered timestamps.

---

## Billing Channel Notes

- **Direct vs. hosted rates**: `canonical_models.json` stores rates per billing channel (`anthropic_direct`, `openai_direct`, `google_gemini`, `google_vertex`, `aws_bedrock`). Antigravity's Google-billed overrides live in `overlays/antigravity.json` under `google_antigravity`.
- **Sparse runtime channel overrides**: Each plugin compiles its default channel into `models.<id>.pricing` and only emits `models.<id>.channel_pricing.<alt>` when an alternate channel's rates actually differ.
- **Runtime overrides**: Users can always override without modifying the repo using:
  - `--model-catalog <path>` / `TOKEN_USAGE_MODEL_CATALOG` (or legacy `--pricing-file` / `TOKEN_USAGE_PRICING_FILE`, which supports both `schemaVersion: 1` and `schemaVersion: 2`)
  - `TOKEN_USAGE_BILLING_CHANNEL` (e.g., `anthropic_direct`, `google_vertex`, `aws_bedrock`)
  - `TOKEN_USAGE_MODEL_PRICING` and `TOKEN_USAGE_MODEL_CONTEXT_LIMITS`
