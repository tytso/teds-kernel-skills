# token-usage Signing Keys & Epoch Rotation Guide

This guide explains how `token-usage` release signing keys work, how to
generate them, how to perform a **planned key-epoch rotation**, and how to
recover if an old private key is lost or compromised.

For routine releases under the current key epoch, see
[release-checklist.md](release-checklist.md).

## Mental model: three numbers

Every signed `token-usage-release.json` carries three monotonic numbers:

| Field | Meaning | When it changes |
| --- | --- | --- |
| `release_sequence` | Strictly increasing counter across all releases on a channel (tracked in `--sequence-ledger`). Prevents rollback attacks. | Every release (`1`, `2`, `3`, …). |
| `key_epoch` | Signing-key generation within a `bootstrap_generation`. Existing installs follow a signed `key_transitions` chain (`1 -> 2 -> 3 ...`) automatically with no user action. | Planned key rotation while you still hold both old and new private keys. |
| `bootstrap_generation` | Hardcoded trust root pinned in `scripts/release_manifest.py`. Cannot be changed via remote update. | Emergency recovery only, if an old private key is lost or compromised. |

All private keys, `sequence-ledger.json`, `sequence-ledger.artifacts/`, and
`transitions.json` **must live outside the Git checkout** (for example, in
`~/token-usage-signing/`). `build_release.py` rejects any path inside the
repository.

---

## 1. Generating a signing key pair (OpenSSL ≥ 3.5)

Every signing epoch uses **two** independent private keys: one **Ed25519**
key and one **ML-DSA-65** (post-quantum) key.

```sh
SIGN_DIR="$HOME/token-usage-signing"
mkdir -p "$SIGN_DIR"
chmod 700 "$SIGN_DIR"

# Locate OpenSSL >= 3.5 (adjust if installed elsewhere)
OPENSSL="${OPENSSL_BIN:-/opt/homebrew/opt/openssl@3/bin/openssl}"
"$OPENSSL" version

# Generate private keys (use epoch-tagged filenames when rotating)
"$OPENSSL" genpkey -algorithm ED25519   -out "$SIGN_DIR/ed25519-epoch1.pem"
"$OPENSSL" genpkey -algorithm ML-DSA-65 -out "$SIGN_DIR/mldsa65-epoch1.pem"
chmod 600 "$SIGN_DIR/ed25519-epoch1.pem" "$SIGN_DIR/mldsa65-epoch1.pem"
```

Back up the private keys offline (encrypted) immediately.

To print the raw Base64 public keys (needed when initializing a new
`bootstrap_generation` in `scripts/release_manifest.py`):

```sh
python3 - "$OPENSSL" "$SIGN_DIR/ed25519-epoch1.pem" "$SIGN_DIR/mldsa65-epoch1.pem" <<'PY'
import base64, sys
from pathlib import Path
sys.path.insert(0, "common-plugins/scripts")
import build_release as br

openssl, ed_path, ml_path = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
ed_raw = br._extract_raw_public_key(openssl, ed_path, 32)
ml_raw = br._extract_raw_public_key(openssl, ml_path, 1952)
print("PRODUCTION_ED25519_PUBLIC_KEY_B64 =", repr(base64.b64encode(ed_raw).decode("ascii")))
print("PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64 =", repr(base64.b64encode(ml_raw).decode("ascii")))
PY
```

---

## 2. Planned key-epoch rotation (`epoch N -> N+1`)

Use a planned epoch rotation whenever you want to replace your signing keys
routinely and **still have both old private keys** (Ed25519 and ML-DSA-65).
Existing installations will verify the dual-signed transition record and
accept the new keys automatically on their next update.

### Step 1: Generate the new epoch's key pair

```sh
SIGN_DIR="$HOME/token-usage-signing"
OPENSSL="${OPENSSL_BIN:-/opt/homebrew/opt/openssl@3/bin/openssl}"
OLD_EPOCH="1"
NEW_EPOCH="2"
NEXT_SEQ="10"   # release_sequence of the first release signed by NEW_EPOCH

"$OPENSSL" genpkey -algorithm ED25519   -out "$SIGN_DIR/ed25519-epoch${NEW_EPOCH}.pem"
"$OPENSSL" genpkey -algorithm ML-DSA-65 -out "$SIGN_DIR/mldsa65-epoch${NEW_EPOCH}.pem"
chmod 600 "$SIGN_DIR/ed25519-epoch${NEW_EPOCH}.pem" "$SIGN_DIR/mldsa65-epoch${NEW_EPOCH}.pem"
```

### Step 2: Create and append the dual-signed key-transition record

`create-transition` signs the transition with **all four keys** (old Ed25519,
old ML-DSA-65, new Ed25519, new ML-DSA-65), verifies the full cumulative
chain from epoch 1, and appends it atomically to `--transitions-file`:

```sh
python3 common-plugins/scripts/build_release.py create-transition \
  --repo . \
  --bootstrap-generation 1 \
  --from-key-epoch "$OLD_EPOCH" \
  --to-key-epoch "$NEW_EPOCH" \
  --not-before-release-seq "$NEXT_SEQ" \
  --old-ed25519-key "$SIGN_DIR/ed25519-epoch${OLD_EPOCH}.pem" \
  --old-ml-dsa-65-key "$SIGN_DIR/mldsa65-epoch${OLD_EPOCH}.pem" \
  --new-ed25519-key "$SIGN_DIR/ed25519-epoch${NEW_EPOCH}.pem" \
  --new-ml-dsa-65-key "$SIGN_DIR/mldsa65-epoch${NEW_EPOCH}.pem" \
  --transitions-file "$SIGN_DIR/transitions.json"
```

Notes:
- `--transitions-file` holds a **cumulative JSON array** of every transition
  in the current `bootstrap_generation` (`1->2`, `2->3`, …). Never delete
  earlier entries from it; older installs starting from epoch 1 need the full
  chain to reach the current epoch.
- Keep `$SIGN_DIR/transitions.json` backed up alongside
  `$SIGN_DIR/sequence-ledger.json`.
- A single `bootstrap_generation` supports up to 64 transitions (within the
  512 KiB `MAX_ENVELOPE_BYTES` ceiling).

### Step 3: Update `release-config.json` and publish under the new epoch

Update `~/token-usage-signing/release-config.json` to point to the new epoch's
keys, the new `key_epoch`, and `transitions.json`:

```json
{
  "ed25519_key": "ed25519-epoch2.pem",
  "ml_dsa_65_key": "mldsa65-epoch2.pem",
  "transitions_file": "transitions.json",
  "bootstrap_generation": 1,
  "key_epoch": 2
}
```

Then run `publish_release.py` as usual (see
[release-checklist.md](release-checklist.md)):

```sh
./common-plugins/scripts/publish_release.py
```

`publish_release.py` / `build_release.py` binds the SHA-256 of the transition
chain into the signed manifest (`transitions_sha256`), ensures
`release_sequence >= not_before_release_seq`, and round-trip verifies the
entire chain starting from the hardcoded epoch-1 keys in `release_manifest.py`
before publishing.

---

## 3. Emergency recovery (lost or compromised key)

If an old private key is lost or compromised, **do not attempt to fabricate a
key transition**. Self-update intentionally refuses to cross a
`bootstrap_generation` boundary automatically, so an attacker who compromises
GitHub cannot swap trust roots silently.

Instead, perform a `bootstrap_generation` bump:

1. **Generate a fresh Ed25519 + ML-DSA-65 key pair** (Section 1 above) and
   extract their Base64 public keys.
2. **Update the hardcoded starting pins** in
   `scripts/release_manifest.py` across **all three variants** (keeping all
   three copies byte-identical):
   - `PRODUCTION_BOOTSTRAP_GENERATION` -> increment by 1 (e.g., `1` -> `2`).
   - `PRODUCTION_KEY_EPOCH` -> reset to `1`.
   - `PRODUCTION_MIN_RELEASE_SEQUENCE` -> set to the new release's
     `release_sequence` (which must still be strictly greater than the
     highest sequence number in `sequence-ledger.json`).
   - `PRODUCTION_ED25519_PUBLIC_KEY_B64` -> new Ed25519 public key.
   - `PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64` -> new ML-DSA-65 public key.
3. **Bump the unified version**, run
   `common-plugins/scripts/run_all_tests.sh --release-rehearse`, commit, and
   push `main` (and wait for `mirror-token-usage.yaml`).
4. **Update `release-config.json` and publish** using the **same**
   `sequence_ledger` (set `"bootstrap_generation": 2`, `"key_epoch": 1`,
   `"transitions_file": ""`, and the new key filenames; archive the old
   `transitions.json` so it isn't reused):

```sh
./common-plugins/scripts/publish_release.py
```

5. **Update recovery instructions** on
   `https://thunk.org/token-usage/installation.html` so existing users can
   manually install the new trust-root archive.
