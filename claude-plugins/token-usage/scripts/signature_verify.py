#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Portable Ed25519 and ML-DSA-65 signature verification (stdlib-only).

This module is shared byte-for-byte across the Antigravity, Claude Code, and
Codex variants of token-usage.  It lazy-loads the vendored pure-Python
verifiers in ``scripts/_vendor/`` by absolute path so verification works under
``python -I`` isolated mode and from a detached helper's private work
directory, with zero import overhead on MCP server startup or status-line hot
paths.

Never use these pure-Python verifiers for private-key operations.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Optional, Tuple

ED25519_PUBLIC_KEY_BYTES = 32
ED25519_SIGNATURE_BYTES = 64
ML_DSA_65_PUBLIC_KEY_BYTES = 1952
ML_DSA_65_SIGNATURE_BYTES = 3309
ML_DSA_MAX_CONTEXT_BYTES = 255

# RFC 8032 Ed25519 field prime p = 2^255 - 19 and subgroup order L.
_ED25519_Q = 2**255 - 19
_ED25519_L = 2**252 + 27742317777372353535851937790883648493

_VENDOR_CACHE: Dict[Tuple[str, str], ModuleType] = {}
_VENDOR_LOCK = threading.Lock()


class VerifierUnavailableError(RuntimeError):
    """Raised when a bundled signature verification module cannot be loaded."""


def _vendor_dir(vendor_dir: Optional[Path] = None) -> Path:
    if vendor_dir is not None:
        return Path(vendor_dir)
    return Path(__file__).resolve().parent / "_vendor"


def _load_vendor_module(name: str, filename: str, vendor_dir: Optional[Path] = None) -> ModuleType:
    vdir = _vendor_dir(vendor_dir)
    path = vdir / filename
    cache_key = (name, str(path))
    with _VENDOR_LOCK:
        cached = _VENDOR_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if not path.is_file():
            raise VerifierUnavailableError(f"Bundled {name} verifier is missing: {path}")
        mod_name = f"_token_usage_vendor_{name}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(path))
            if spec is None or spec.loader is None:
                raise VerifierUnavailableError(f"Could not create module spec for {name} verifier: {path}")
            module = importlib.util.module_from_spec(spec)
            # Register temporarily in sys.modules during exec so dataclass / type
            # introspection (e.g. Python 3.9+ annotations) resolves cleanly.
            prev = sys.modules.get(mod_name)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            finally:
                if prev is None:
                    sys.modules.pop(mod_name, None)
                else:
                    sys.modules[mod_name] = prev
        except VerifierUnavailableError:
            raise
        except Exception as exc:
            raise VerifierUnavailableError(f"Failed to load bundled {name} verifier ({path}): {exc}") from exc
        _VENDOR_CACHE[cache_key] = module
        return module


def clear_verifier_cache() -> None:
    """Clear cached vendor module objects (for tests)."""
    with _VENDOR_LOCK:
        _VENDOR_CACHE.clear()


def _as_bytes(value: Any) -> Optional[bytes]:
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return None


def check_verifiers_available(vendor_dir: Optional[Path] = None) -> Tuple[bool, Optional[str]]:
    """Return (True, None) if both bundled verifiers load, else (False, reason)."""
    try:
        ed = _load_vendor_module("ed25519", "ed25519.py", vendor_dir=vendor_dir)
        ml = _load_vendor_module("mldsa", "mldsa.py", vendor_dir=vendor_dir)
        if not callable(getattr(ed, "checkvalid", None)):
            raise VerifierUnavailableError("Bundled ed25519 verifier is missing checkvalid()")
        if not hasattr(ml, "VerificationKey") or not hasattr(ml, "ParameterSet"):
            raise VerifierUnavailableError("Bundled mldsa verifier is missing VerificationKey/ParameterSet")
    except VerifierUnavailableError as exc:
        return False, str(exc)
    return True, None


def verify_ed25519(
    public_key: bytes,
    message: bytes,
    signature: bytes,
    *,
    vendor_dir: Optional[Path] = None,
) -> bool:
    """Verify a pure Ed25519 signature (RFC 8032) with strict canonicality checks.

    Returns True iff the signature is valid, False for any malformed or invalid
    inputs, and raises VerifierUnavailableError if the bundled module cannot load.
    """
    ed = _load_vendor_module("ed25519", "ed25519.py", vendor_dir=vendor_dir)
    pk = _as_bytes(public_key)
    msg = _as_bytes(message)
    sig = _as_bytes(signature)
    if pk is None or msg is None or sig is None:
        return False
    if len(pk) != ED25519_PUBLIC_KEY_BYTES or len(sig) != ED25519_SIGNATURE_BYTES:
        return False

    # RFC 8032 Section 5.1.3 & 5.1.7: require canonical field elements y < p
    # for both A (public key) and R, reject non-canonical negative zero x = 0
    # with sign bit 1 (which occurs precisely when y == 1 or y == p - 1), and
    # require canonical scalar 0 <= S < L.
    y_pk = int.from_bytes(pk, "little") & ((1 << 255) - 1)
    y_r = int.from_bytes(sig[:32], "little") & ((1 << 255) - 1)
    s_val = int.from_bytes(sig[32:], "little")
    if y_pk >= _ED25519_Q or y_r >= _ED25519_Q or s_val >= _ED25519_L:
        return False
    if ((y_pk == 1 or y_pk == _ED25519_Q - 1) and (pk[31] & 0x80)) or (
        (y_r == 1 or y_r == _ED25519_Q - 1) and (sig[31] & 0x80)
    ):
        return False

    try:
        ed.checkvalid(sig, msg, pk)
    except (ValueError, ArithmeticError, getattr(ed, "SignatureMismatch", Exception)):
        return False
    return True


def verify_ml_dsa_65(
    public_key: bytes,
    message: bytes,
    signature: bytes,
    *,
    context: bytes = b"",
    vendor_dir: Optional[Path] = None,
) -> bool:
    """Verify a FIPS 204 ML-DSA-65 signature.

    Returns True iff the signature is valid, False for any malformed or invalid
    inputs, and raises VerifierUnavailableError if the bundled module cannot load.
    """
    ml = _load_vendor_module("mldsa", "mldsa.py", vendor_dir=vendor_dir)
    pk = _as_bytes(public_key)
    msg = _as_bytes(message)
    sig = _as_bytes(signature)
    ctx = _as_bytes(context)
    if pk is None or msg is None or sig is None or ctx is None:
        return False
    if (
        len(pk) != ML_DSA_65_PUBLIC_KEY_BYTES
        or len(sig) != ML_DSA_65_SIGNATURE_BYTES
        or len(ctx) > ML_DSA_MAX_CONTEXT_BYTES
    ):
        return False

    try:
        vk = ml.VerificationKey(pk, parameters=ml.ParameterSet.ML_DSA_65)
        vk.verify(sig, msg, context=ctx)
    except (
        ValueError,
        ml.InvalidVerificationKeyError,
        ml.VerificationError,
        ml.InvalidContextError,
    ):
        return False
    return True
