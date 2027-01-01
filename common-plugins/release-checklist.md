# token-usage Release & Verification Checklist

This runbook walks through cutting, signing, publishing, and verifying a
`token-usage` release across all three harnesses (Antigravity, Claude Code,
and Codex).

- For an overview of how publishing and client-side self-updates work, see
  [release-flow.md](release-flow.md).
- For signing key creation, planned key-epoch rotations, and lost-key
  recovery, see [key-rotation.md](key-rotation.md).

---

## Prerequisites & one-time setup

### 1. OpenSSL ≥ 3.5

Required for ML-DSA-65 signing. `build_release.py` automatically checks
`/opt/homebrew/opt/openssl@3/bin/openssl`,
`/usr/local/opt/openssl@3/bin/openssl`, `/opt/local/bin/openssl`, and `PATH`.
If yours is elsewhere, set `"openssl_bin"` in `release-config.json` or export
`OPENSSL_BIN`.

### 2. Fine-grained GitHub Personal Access Token (PAT)

Create a dedicated fine-grained PAT locked away alongside your private signing
keys (for example, `~/token-usage-signing/github-pat.txt`, `chmod 600`):

- **Repository access**: **Only select repositories**:
  - `tytso/teds-kernel-skills`
  - `tytso/agy-token-usage`
  - `tytso/claude-token-usage`
  - `tytso/codex-token-usage`
- **Repository permissions**:
  - **Contents: Read and write** (create tags, create/edit/publish releases,
    upload release assets, read commits/trees)
  - **Metadata: Read-only** (mandatory default)
  - **Actions: Read-only** *(optional — only if you also use `gh run watch`)*
- No other repository or account permissions are needed.

### 3. External signing directory & `release-config.json`

Keep all signing state in a private directory **outside** the Git checkout
(for example, `~/token-usage-signing`, `chmod 700`). Every release script
refuses paths inside the repository so secrets and release artifacts can never
be committed by accident.

Create `~/token-usage-signing/release-config.json` (relative paths resolve
relative to `release-config.json`'s directory):

```json
{
  "ed25519_key": "ed25519-epoch1.pem",
  "ml_dsa_65_key": "mldsa65-epoch1.pem",
  "sequence_ledger": "sequence-ledger.json",
  "transitions_file": "",
  "bootstrap_generation": 1,
  "key_epoch": 1,
  "output_base_dir": "releases",
  "gh_token_file": "github-pat.txt",
  "thunk_rsync_target": "thunk.org:/path/to/www/token-usage/",
  "thunk_base_url": "https://thunk.org/token-usage"
}
```

- **`gh_token_file`** *(optional)*: path to a file containing your
  fine-grained GitHub PAT. When present, `publish_release.py` reads its
  contents and sets `GH_TOKEN` in its execution environment (and uses it for
  all GitHub API calls). If omitted, `publish_release.py` uses an already-set
  `GH_TOKEN` environment variable.
- **`sequence_ledger`**: **you do not construct this file by hand.** On your
  first release, `build_release.py` creates `sequence-ledger.json`
  automatically along with a sibling `sequence-ledger.artifacts/` snapshot
  directory and `.lock` file. `publish_release.py` reads it to automatically
  choose the next `release_sequence` (`1` on first release, `max + 1` on each
  new commit, or automatically reusing the existing sequence when resuming a
  partially completed release for the exact same commit). Back up
  `sequence-ledger.json` and `sequence-ledger.artifacts/`, and share the same
  authoritative copy across any machine you sign releases from.

---

## 1. Automated tests and pre-release rehearsal

### On every commit (offline verification)

```sh
common-plugins/scripts/run_all_tests.sh
```

Runs all unit and Node.js panel tests (`TOKEN_USAGE_REQUIRE_NODE=1`, zero
skips), model-catalog sync, byte-identical shared-file checks, cross-variant
unified version agreement, `agy plugin validate --strict`,
`claude plugin validate`, the default rollup canary, and `git diff --check`.

### Before cutting a release (real-host rehearsal)

```sh
common-plugins/scripts/run_all_tests.sh --release-rehearse
```

`--release-rehearse` is opt-in rather than part of the default run because it
requires **OpenSSL ≥ 3.5** and all three real host CLIs (**`agy`**,
**`claude`**, **`codex`**) installed locally, which standard CI runners do not
have. In addition to all standard checks, it runs:

- `common-plugins/scripts/dev_test_release_signing.py`: real OpenSSL ≥ 3.5 key
  generation, SPKI DER checks, signing, and pure-Python round-trip
  verification.
- `common-plugins/scripts/dev_rehearse_verified_updates.py`: end-to-end
  detached `start_update()` upgrades (`v1 -> v2 -> v3` with an
  `epoch 1 -> epoch 2` key transition, approval-digest mismatch abort,
  `CLAUDE_PLUGIN_DATA` preservation, and unmodified production-key rejection)
  inside disposable `HOME` sandboxes while asserting your real plugin and
  rollup directories remain untouched.

### Portable CI matrix

Before tagging, confirm `.github/workflows/check-model-catalog.yaml` is green
on the release commit across Windows, macOS, and Linux (Python 3.9 and 3.13,
Node.js installed, `TOKEN_USAGE_REQUIRE_NODE=1`).

---

## 2. Bump version and push `main`

`run_all_tests.sh` already enforces that all three variants agree on one
unified version across their manifests, `PLUGIN_VERSION`, and `APP_VERSION`.
Make sure that unified version has been bumped above the last published
release on `origin/main`, commit, and push:

```sh
git push origin main
```

Pushing `main` triggers `.github/workflows/mirror-token-usage.yaml` to push
the `git subtree split` commits to `tytso/{agy,claude,codex}-token-usage`.
`publish_release.py` automatically polls for those split commits (up to ~2
minutes), so you can run it right after pushing.

---

## 3. Build, sign, publish, mirror, upload, and verify

First, do a quick dry run to confirm the commit, unified version, and
auto-selected `release_sequence` without writing or publishing anything
(`--config` defaults to `~/token-usage-signing/release-config.json`):

```sh
./common-plugins/scripts/publish_release.py --dry-run
```

When the summary looks right, run the full release:

```sh
./common-plugins/scripts/publish_release.py
```

`publish_release.py` prints progress through six steps and aborts with a clear
error message if anything fails:

1. **`[1/6]` Validate** clean working tree, config paths (all outside
   checkout), unified version, and next `release_sequence` from
   `sequence-ledger.json`.
2. **`[2/6]` Build & dual-sign** into `<output_base_dir>/token-usage-v<version>/`:
   - `token-usage-release.json`
   - `agy-token-usage-<version>.zip`
   - `claude-token-usage-<version>.zip`
   - `codex-token-usage-<version>.zip`
   (round-trip verified with the bundled pure-Python verifier).
3. **`[3/6]` Publish source release `token-usage-v<version>` on
   `tytso/teds-kernel-skills` atomically**:
   - Creates a private **draft** GitHub release targeting `$COMMIT` (`draft:
     true`, invisible to users, no public Git tag yet).
   - Uploads all four files (`token-usage-release.json` and the three `.zip`
     archives) to that draft.
   - Reads back the uploaded assets from GitHub and verifies every file's
     byte count and SHA-256 digest against the local build output.
   - Only after all four uploads verify cleanly, flips the release from draft
     to **published** (`draft: false`), which atomically creates the
     `token-usage-v<version>` Git tag on `$COMMIT` and makes the complete
     release public all at once (so nobody ever sees a half-uploaded release).
4. **`[4/6]` Mirror** the exact signed assets to `tytso/agy-token-usage`,
   `tytso/claude-token-usage`, and `tytso/codex-token-usage` under tag
   `v<version>` on each mirror's matching `tree_sha` split commit (using the
   same atomic draft → upload → verify → publish flow).
5. **`[5/6]` Upload** all four files verbatim to `thunk_rsync_target`.
6. **`[6/6]` Read-back verify** all three GitHub mirrors (`tree_sha` + asset
   digests) and all four HTTPS URLs on `https://thunk.org/token-usage/`.

**Resuming after an error:** every step is idempotent. If publication aborts
mid-way (for example, a transient network error or `rsync` failure), fix the
cause and re-run the exact same command — `publish_release.py` automatically
reuses the recorded `release_sequence` and signed artifacts for that commit,
verifies already-published assets, and finishes the remaining steps. Useful
flags: `--build-only`, `--skip-thunk`, `--commit <sha>`,
`--release-sequence <N>`.

---

## 4. Trigger and verify self-update on each host

`token-usage` **never** auto-updates on its own in the background — checking
for updates only reports that the new version is available, and the upgrade
only starts when you explicitly trigger it.

On each harness (**Antigravity**, **Claude Code**, and **Codex**):

1. **Check GitHub and compare against `thunk.org`**:
   - **In the UI panel** (Settings → **Plugin Updates**): click **Check**,
     then click **Compare thunk.org**.
   - **In chat**: ask *"Check for a token-usage plugin update"* (calls
     `check_token_usage_plugin_update` with `force: true`), then ask
     *"Compare the token-usage release on GitHub against thunk.org"* (calls
     `check_token_usage_plugin_update` with `compare_thunk: true`).
   - Confirm both checks succeed and report GitHub and `thunk.org` in
     agreement on the new version, sequence number, and manifest SHA-256.
2. **Trigger the self-update and verify it completes**:
   - **In the UI panel**: click **Update to v\<version\>**. While the detached
     updater is running, the buttons disable and **Plugin Updates** displays
     the live progress message (`last_update.message` or
     `"Update in progress..."`), polling automatically until it finishes.
   - **In chat**: ask *"Update the token-usage plugin"*. The agent launches
     the detached updater and polls `check_token_usage_plugin_update` until
     `update_running` becomes `false`, then reports `last_update.message`.
   - Confirm the update succeeds cleanly, and restart
     `token-usage_token-usage-mcp` (or the host app) if `restart_required` is
     reported.
