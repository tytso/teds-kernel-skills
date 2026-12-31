# token-usage Release & Verification Checklist

This checklist separates **automated offline tests** from **real-host
end-to-end rehearsal evidence** and enforces pre/post snapshots of real user
data directories before any release is published.

## 1. Automated offline verification

Run on every commit and before tagging a release:

1. `common-plugins/scripts/run_all_tests.sh`
   - Requires zero skipped checks (`TOKEN_USAGE_REQUIRE_NODE=1` with Node.js
     installed, `agy plugin validate --strict`, `claude plugin validate`,
     model-catalog sync, byte-identical shared files, and untouched default
     rollup canary).
2. `git diff --check HEAD^ HEAD`
3. Portable CI matrix (`.github/workflows/check-model-catalog.yaml`):
   Windows, macOS, and Linux on Python 3.9 and 3.13 with Node.js installed
   and `TOKEN_USAGE_REQUIRE_NODE=1`.

## 2. Real-host end-to-end rehearsal (disposable sandboxes)

Before cutting a release, run the real-host rehearsal inside disposable
`HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`,
and `TOKEN_USAGE_ROLLUP_DIR` sandboxes:

```sh
python3 common-plugins/scripts/dev_test_release_signing.py
python3 common-plugins/scripts/dev_rehearse_verified_updates.py
```

The rehearsal enforces:

- **Real user directory snapshots**: snapshots `~/.gemini/config/token-usage`,
  `~/.gemini/config/plugins`, `~/.claude/plugins/data`,
  `~/.codex/plugins/data`, and the default `token-usage/rollups` directory
  before and after and asserts zero changes.
- **Unmodified production rejection**: fixture keys are patched only into a
  disposable copy; the unmodified production plugin must reject fixture
  signatures.
- **Successive signed upgrades + key transition**: upgrades v1 -> v2 -> v3
  across an `epoch 1 -> epoch 2` key transition on Antigravity, Claude Code,
  and Codex.
- **Approval binding**: rejects a changed manifest (`--expected-manifest-sha256`
  mismatch) before touching the installed plugin.
- **Claude data preservation**: confirms `CLAUDE_PLUGIN_DATA/history_index.sqlite3`
  survives across versioned subdirectories (`releases/<seq>-<ver>/`).
- **Verification latency budget**: pure local verification (key transition +
  Ed25519 + ML-DSA-65 + SHA-256 + `safe_extract_zip`) must stay well under
  30 seconds.

### Recorded rehearsal evidence

- **Platform**: macOS (Apple Silicon), Python 3.13.7, Node.js v22.23.4, OpenSSL 3.6.5
- **Host CLIs verified**:
  - Antigravity `agy 1.6.7`: v1 (`1.7.0`) -> v2 (`1.7.1`) -> v3 (`1.7.2`, key transition) + mismatch abort: **PASS**
  - Claude Code `claude 2.1.358`: v1 (`1.7.0`) -> v2 (`1.7.1`) -> v3 (`1.7.2`, key transition) + mismatch abort + `CLAUDE_PLUGIN_DATA` survival: **PASS**
  - Codex `codex-cli 0.180.0`: v1 (`1.7.0`) -> v2 (`1.7.1`) -> v3 (`1.7.2`, key transition) + mismatch abort: **PASS**
- **Measured pure local verification time**: ~30.7 ms (well under 30 s budget)
- **Second-review fix series (`provenance-rewrite2`, `S-01`–`S-25`)**:
  - `common-plugins/scripts/dev_test_release_signing.py` (real OpenSSL 3.5+ with SPKI DER checks, cross-generation monotonic ledger, non-destructive `--output-dir`, and archive preflight extraction): **PASS**
  - `common-plugins/scripts/dev_rehearse_verified_updates.py` (detached `start_update()` across `agy`, `claude`, and `codex`, v1 `1.7.0` -> v2 `1.7.1` -> v3 `1.7.2` with key transition + mismatch abort): **PASS**
  - `common-plugins/scripts/run_all_tests.sh` (all 3 suites, shared-file byte equality, model catalog sync, `agy plugin validate --strict`, `claude plugin validate`, zero skips): **PASS**
- **Detached helper rehearsal**: executed via real `start_update()` launching
  detached `python -I -B` subprocesses with outbound network blocked
- **Real `$HOME` plugin & rollup directories**: untouched (pre/post snapshot match)
- **Unverified host/platform pairings & follow-up manual checks**:
  - Linux real host CLIs (`agy`, `claude`, `codex`): unverified locally (covered by automated offline tests in Linux CI matrix)
  - Windows real host CLIs (`agy`, `claude`, `codex`): unverified locally (run native Windows CI for drive-qualified paths, `msvcrt` simultaneous init/empty-file locking, and NTFS reparse points before shipping)
  - Real-host unsigned-predecessor -> `1.7.0` upgrade from Git/reviewed archives with legacy `0755` dirs, multi-scope Claude installs, and slow/hung network latency checks (Work 8 escalation indicators): verify in staging before cutting the `1.7.0` release tag

## 3. Release build, publication, and read-back

1. Build and dual-sign from one reviewed commit using `common-plugins/scripts/build_release.py`
   with private keys, a fresh per-release `--output-dir`, and a single
   explicit, backed-up authoritative `--sequence-ledger` shared across all
   signing machines (all outside the Git checkout). Use
   `build_release.py create-transition ...` for planned epoch rotations.
2. Publish the source GitHub release tagged `token-usage-v<version>` with
   `token-usage-release.json` and all three `.zip` archives.
3. Verify `.github/workflows/mirror-token-usage-release.yaml` publishes
   byte-identical assets to `tytso/agy-token-usage`, `tytso/claude-token-usage`,
   and `tytso/codex-token-usage` under tag `v<version>` on the exact
   `tree_sha` split commits.
4. Upload the identical `token-usage-release.json` and `.zip` archives to
   `https://thunk.org/token-usage/`.
5. Read back all three mirrors and `https://thunk.org/token-usage/token-usage-release.json`,
   confirming matching byte counts and SHA-256 digests, and run one ordinary
   check plus one explicit `compare_thunk=true` check per host.
