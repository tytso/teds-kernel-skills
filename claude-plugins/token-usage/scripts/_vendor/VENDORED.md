# Vendored Cryptographic Verification Modules

These modules are bundled verbatim so `token-usage` can verify dual-signed
(Ed25519 + ML-DSA-65) release manifests on Windows, macOS, and Linux using only
Python's standard library (Python 3.9+), with zero external binaries or
third-party packages.

Both modules are lazy-loaded by `scripts/signature_verify.py` only during
update verification. Neither module is imported during MCP server startup or
status-line hot paths. Never use these pure-Python modules for private-key
operations.

## 1. `ed25519.py`

- **Upstream project**: `securesystemslib` (`securesystemslib/_vendor/ed25519/ed25519.py`)
- **Upstream version**: `1.6.0`
- **Source archive**: `securesystemslib-1.6.0.tar.gz` (PyPI SHA-256: `b16e07c32bb41174c2ee2fb18f478ebe0d52e0e7c1fb085ce89c990452a35977`)
- **File SHA-256**: `8021f85b12579c88a677f8f379fd922805f55e55f4ef8493d0e79c9c7060ce93`
- **License**: CC0 1.0 Universal (Public Domain Dedication). Original authors:
  Daniel J. Bernstein, Donald Stufft, Alex Gaynor, Greg Price.
- **Audit notes**: Pure Python using only `hashlib.sha512`. `signature_verify.py`
  adds strict RFC 8032 canonicality checks (`0 <= S < L`, `0 <= y < 2^255 - 19`
  for both the public key and `R`) and exact byte-length validation (`32`-byte
  public key, `64`-byte signature) before calling `checkvalid`.

## 2. `mldsa.py`

- **Upstream project**: `mldsa` (`src/mldsa/mldsa.py`) by Filippo Valsorda
- **Upstream version**: `1.0.1`
- **Source archive**: `mldsa-1.0.1.tar.gz` (PyPI SHA-256: `005a296d138448d9210a1f36bdc3190d30a19595f1bbf2b92aa537049d797a31`)
- **File SHA-256**: `0e8885d01ed76919f3152caa160f90949c03efc6a3748865aaf4beb2737c7a4a`
- **License**: CC0 1.0 Universal or 0BSD (Zero-Clause BSD):
  > Permission to use, copy, modify, and/or distribute this software for any
  > purpose with or without fee is hereby granted.
  >
  > THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
  > WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
  > MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY
  > SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
  > WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
  > ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR
  > IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
- **Audit notes**: Pure Python (Python 3.8+, `hashlib.shake_128`/`shake_256`
  only). Audited for FIPS 204 ML-DSA-65 compliance:
  - Enforces exact public key size (`1952` bytes) and signature size (`3309` bytes).
  - Enforces strict `HintBitUnpack` checks: monotonic hint indices within each
    polynomial, total hint count `<= ω` (`55`), and zero trailing padding bytes.
  - Enforces `||z||_∞ < γ1 - β` (`2^19 - 49*4`).
  - Enforces context length `<= 255` bytes.

## Refresh instructions

1. Download the pinned sdist from PyPI and verify its SHA-256 against the
   release record.
2. Extract the single module file, inspect the diff against the previous
   vendored copy, and re-audit all length, norm, hint, and canonicality checks.
3. Update the recorded version and SHA-256 hashes in this file and in
   `tests/test_signature_verify.py`.
4. Copy `scripts/_vendor/*` byte-for-byte to all three plugin variants
   (`agy-plugins`, `claude-plugins`, `codex-plugins`) and run
   `common-plugins/scripts/run_all_tests.sh`.
