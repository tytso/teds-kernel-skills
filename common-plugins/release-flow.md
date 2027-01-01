# How a token-usage Release Flows

This document explains the end-to-end architecture of a `token-usage`
release: what happens on the maintainer's machine during publication, and what
`scripts/self_update.py` does on a user's machine when checking for or
installing an update.

For the step-by-step release procedure, see
[release-checklist.md](release-checklist.md). For signing key creation and
rotation, see [key-rotation.md](key-rotation.md).

---

## 1. Publishing side (maintainer machine)

All three variants (Antigravity, Claude Code, and Codex) share one unified
version number (for example, `1.7.0`) and are packaged from **one committed
Git revision** on `main`:

1. **Git mirroring on push to `main`**:
   Pushing `main` triggers `.github/workflows/mirror-token-usage.yaml`, which
   uses `git subtree split` to push each variant's subdirectory to its mirror
   repository (`tytso/agy-token-usage`, `tytso/claude-token-usage`,
   `tytso/codex-token-usage`).
2. **Deterministic local build and dual-signing (`build_release.py`)**:
   `common-plugins/scripts/publish_release.py` calls `build_release.py`, which
   exports each variant directly from the committed Git tree (never from the
   working tree), builds three deterministic `.zip` archives
   (`agy-token-usage-<version>.zip`, `claude-token-usage-<version>.zip`,
   `codex-token-usage-<version>.zip`), and dual-signs
   `token-usage-release.json` locally with Ed25519 + ML-DSA-65. It round-trip
   verifies every signature and archive digest with the bundled pure-Python
   verifier and records the release in `sequence-ledger.json`.
3. **Atomic source release on `tytso/teds-kernel-skills`**:
   `publish_release.py` creates a private GitHub **draft** release (invisible
   to users, no public Git tag yet), uploads all four files, reads them back
   to verify every uploaded byte size and SHA-256 digest, and only then flips
   the release to **published** — atomically creating the
   `token-usage-v<version>` Git tag on the release commit and exposing the
   complete release all at once.
4. **Local mirroring to per-harness repos (`mirror_release_assets.py`)**:
   `publish_release.py` calls `mirror_release_assets.py` locally to copy the
   exact signed `token-usage-release.json` and per-host `.zip` archive
   (never rebuilding or re-zipping) to `tytso/agy-token-usage`,
   `tytso/claude-token-usage`, and `tytso/codex-token-usage` under tag
   `v<version>`, targeting each mirror's split commit whose Git tree SHA
   matches `hosts.<host>.tree_sha`, using the same atomic
   draft → upload → verify → publish flow.
5. **Independent mirror on `thunk.org` and read-back verification**:
   `publish_release.py` copies all four files verbatim to
   `https://thunk.org/token-usage/` via `rsync`, then reads back all three
   GitHub mirrors (`tree_sha` + asset bytes) and all four HTTPS URLs on
   `thunk.org` to confirm byte-for-byte equality with the local build output.

---

## 2. User side (self-update on the user's computer)

On a user's machine, `scripts/self_update.py` verifies every release using
the `PRODUCTION_*` public keys hardcoded in `scripts/release_manifest.py`
(environment variables and `host.json` cannot override these keys).

**Self-update never runs automatically in the background.** Checking for
updates only reports whether a newer signed version is available; an actual
upgrade only runs when the user explicitly clicks **Update** in the UI panel
or asks the agent in chat to install it.

### Ordinary update check (GitHub only)

An ordinary check never contacts `thunk.org` automatically:

1. Fetches
   `https://github.com/tytso/<host>-token-usage/releases/latest/download/token-usage-release.json`
   over HTTPS (enforcing an allowlist of GitHub asset hosts and strict size
   and timeout bounds).
2. Verifies any `key_transitions` chain from epoch 1 to `key_epoch`
   (dual-signed by both old and new keys).
3. Verifies the **Ed25519 signature first**, then **ML-DSA-65**, over the
   exact raw `manifest_b64` bytes with a domain-separation preamble. The
   manifest JSON is parsed only *after* both signatures pass.
4. Checks `bootstrap_generation`, `channel`, and strictly monotonic
   `release_sequence` against local `release-trust.json` (blocking rollback
   or conflicting manifests for an already-seen sequence).
5. Compares `hosts.<host>.version` against the locally installed version and
   reports whether an update is available along with its `manifest_sha256`.

### Explicit `compare_thunk=true` check

Only when the user clicks **Compare thunk.org** in the panel or asks in chat
to compare GitHub against `thunk.org`:

- Fetches `token-usage-release.json` concurrently from **both** GitHub and
  `https://thunk.org/token-usage/token-usage-release.json`, verifies both
  independently with the same dual-signature checks, and compares them to
  detect:
  - **Freeze / withhold attacks** on GitHub (`thunk.org` has a higher signed
    `release_sequence`),
  - **Split-view / equivocation** (different signed manifests for the same
    sequence, or conflicting key-transition chains at shared epochs), or
  - **Publication lag** (GitHub is ahead of `thunk.org`).
- `self_update.py` **only downloads `token-usage-release.json` from
  `thunk.org`** — it never downloads `.zip` archives from `thunk.org`
  automatically. The `.zip` archives hosted on `thunk.org` are for manual
  installation and emergency recovery via
  `https://thunk.org/token-usage/installation.html` (for example, if GitHub
  is unavailable or a `bootstrap_generation` reset requires manual
  reinstallation).

### Installing an update (`update_token_usage_plugin`)

When the user triggers an update:

1. Stages a private copy of the verifier and helper scripts into a temporary
   directory and spawns a detached `python -I -B` subprocess (so it survives
   even while replacing the plugin directory).
2. While the detached helper runs (`update_running: true`), the UI panel
   disables the update buttons, displays the live helper status message
   (`last_update.message` or `"Update in progress..."`), and polls
   automatically until finished; in chat, the agent polls
   `check_token_usage_plugin_update` until `update_running` becomes `false`.
3. Re-fetches and re-verifies `token-usage-release.json` from GitHub and
   confirms its `manifest_sha256` still matches the `expected_manifest_sha256`
   the user approved (aborting if the release changed after approval).
4. Downloads the `.zip` archive from the deterministic tag URL
   `https://github.com/tytso/<host>-token-usage/releases/download/v<version>/<host>-token-usage-<version>.zip`.
5. Verifies exact `archive_size` and `archive_sha256` against the signed
   manifest, extracts safely via `safe_extract_zip` (enforcing path,
   symlink, size, and file-count limits), installs into the host's plugin
   directory (restoring the previous version on failure), and persists the
   new `highest_release_sequence` and `current_key_epoch` in
   `release-trust.json`.
6. Reports completion and prompts the user to restart
   `token-usage_token-usage-mcp` (or the host app) if `restart_required` is
   true.
