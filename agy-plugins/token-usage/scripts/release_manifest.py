#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Strict dual-signed release manifest verification (Ed25519 + ML-DSA-65).

This module is shared byte-for-byte across the Antigravity, Claude Code, and
Codex variants of token-usage.

Verification enforces:
* Bounded envelope and manifest sizes.
* Strict JSON parsing (no duplicate keys, no NaN/Infinity, no bool-as-int).
* Canonical Base64 decoding (``validate=True`` plus re-encode round-trip).
* Fixed cryptographic domain-separation preambles.
* Local pinning of algorithms, ``bootstrap_generation``, and public keys.
* Ed25519-first verification ordering so unauthenticated bytes never reach
  ML-DSA-65 lattice unpacking.
* Manifest JSON parsing only *after* both signatures pass over the exact
  unmodified bytes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ENVELOPE_FORMAT = "token-usage-release-envelope-v1"
MANIFEST_FORMAT = "token-usage-release-v1"
TRANSITION_FORMAT = "token-usage-key-transition-v1"

RELEASE_DOMAIN_PREAMBLE = b"token-usage-release-v1\n"
TRANSITION_DOMAIN_PREAMBLE = b"token-usage-key-transition-v1\n"

PRODUCT_NAME = "token-usage"
DEFAULT_CHANNEL = "stable"
KNOWN_HOSTS = ("agy", "claude", "codex")

# Locally pinned production verification root (bootstrap_generation = 1).
# Never allow environment variables or host.json to override these keys.
PRODUCTION_BOOTSTRAP_GENERATION = 1
PRODUCTION_KEY_EPOCH = 1
PRODUCTION_MIN_RELEASE_SEQUENCE = 1
PRODUCTION_ED25519_PUBLIC_KEY_B64 = "p+nYPT2GS1ypprNoC09LriPyhyowaCKMqJhwJ7lvSrk="
PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64 = (
    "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"
    "dOtERftyARwNew="
)
PRODUCTION_THUNK_MANIFEST_URL = "https://thunk.org/token-usage/token-usage-release.json"
PRODUCTION_THUNK_INSTALL_URL = "https://thunk.org/token-usage/installation.html"

MAX_ENVELOPE_BYTES = 512 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
MAX_TRANSITION_RECORD_BYTES = 16 * 1024
MAX_KEY_TRANSITIONS = 64
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024

ED25519_PUBLIC_KEY_BYTES = 32
ED25519_SIGNATURE_BYTES = 64
ML_DSA_65_PUBLIC_KEY_BYTES = 1952
ML_DSA_65_SIGNATURE_BYTES = 3309

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ZIP_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.zip$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$")

_ENVELOPE_KEYS = frozenset({"format", "manifest_b64", "signatures", "key_transitions"})
_SIGNATURE_KEYS = frozenset({"ed25519", "ml-dsa-65"})
_MANIFEST_KEYS = frozenset(
    {
        "format",
        "product",
        "channel",
        "bootstrap_generation",
        "key_epoch",
        "release_sequence",
        "source_commit",
        "transitions_sha256",
        "hosts",
    }
)
_HOST_ENTRY_KEYS = frozenset(
    {
        "tree_sha",
        "version",
        "archive_filename",
        "archive_size",
        "archive_sha256",
    }
)
_TRANSITION_ITEM_KEYS = frozenset({"record_b64", "old_signatures", "new_signatures"})
_TRANSITION_RECORD_KEYS = frozenset(
    {
        "format",
        "product",
        "bootstrap_generation",
        "from_key_epoch",
        "to_key_epoch",
        "not_before_release_seq",
        "new_keys",
    }
)
_TRANSITION_NEW_KEY_KEYS = frozenset({"ed25519_public_key_b64", "ml_dsa_65_public_key_b64"})


class ManifestError(ValueError):
    """Base error for malformed or untrusted release metadata."""


class ManifestVerificationError(ManifestError):
    """Raised when signature verification fails."""


class ManifestConflictError(ManifestError):
    """Raised when a forked key-transition record conflicts with previously observed history."""


@dataclass(frozen=True)
class TrustedKeys:
    """Locally pinned verification keys for a bootstrap generation and epoch."""

    bootstrap_generation: int
    key_epoch: int
    ed25519_public_key: bytes
    ml_dsa_65_public_key: bytes
    min_release_sequence: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.bootstrap_generation, bool) or not isinstance(self.bootstrap_generation, int) or self.bootstrap_generation < 1:
            raise ValueError("bootstrap_generation must be a positive integer")
        if isinstance(self.key_epoch, bool) or not isinstance(self.key_epoch, int) or self.key_epoch < 1:
            raise ValueError("key_epoch must be a positive integer")
        if isinstance(self.min_release_sequence, bool) or not isinstance(self.min_release_sequence, int) or self.min_release_sequence < 1:
            raise ValueError("min_release_sequence must be a positive integer")
        if not isinstance(self.ed25519_public_key, bytes) or len(self.ed25519_public_key) != ED25519_PUBLIC_KEY_BYTES:
            raise ValueError(f"ed25519_public_key must be {ED25519_PUBLIC_KEY_BYTES} bytes")
        if not isinstance(self.ml_dsa_65_public_key, bytes) or len(self.ml_dsa_65_public_key) != ML_DSA_65_PUBLIC_KEY_BYTES:
            raise ValueError(f"ml_dsa_65_public_key must be {ML_DSA_65_PUBLIC_KEY_BYTES} bytes")


def production_trusted_keys() -> TrustedKeys:
    """Return the locally pinned production TrustedKeys (fails closed if missing/invalid)."""
    ed_pub = b64decode_strict(
        PRODUCTION_ED25519_PUBLIC_KEY_B64,
        "pinned Ed25519 public key",
        expected_len=ED25519_PUBLIC_KEY_BYTES,
    )
    ml_pub = b64decode_strict(
        PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64,
        "pinned ML-DSA-65 public key",
        expected_len=ML_DSA_65_PUBLIC_KEY_BYTES,
    )
    return TrustedKeys(
        bootstrap_generation=PRODUCTION_BOOTSTRAP_GENERATION,
        key_epoch=PRODUCTION_KEY_EPOCH,
        ed25519_public_key=ed_pub,
        ml_dsa_65_public_key=ml_pub,
        min_release_sequence=PRODUCTION_MIN_RELEASE_SEQUENCE,
    )


def compute_transitions_sha256(transitions: Sequence[bytes]) -> str:
    """Return SHA-256 hex digest binding an ordered list of transition record_bytes.

    Hashes the concatenated fixed-width SHA-256 digests of each decoded
    transition record's exact ``record_bytes`` (yielding ``sha256(b"")`` when
    the chain is empty).
    """
    h = hashlib.sha256()
    for record_bytes in transitions:
        if not isinstance(record_bytes, (bytes, bytearray)):
            raise ManifestError("Transition record must be bytes")
        h.update(hashlib.sha256(bytes(record_bytes)).digest())
    return h.hexdigest()


@dataclass(frozen=True)
class HostReleaseEntry:
    """Verified per-host release artifact entry."""

    host: str
    tree_sha: str
    version: str
    archive_filename: str
    archive_size: int
    archive_sha256: str


@dataclass(frozen=True)
class VerifiedRelease:
    """Authenticated release manifest and host artifact candidate."""

    product: str
    channel: str
    bootstrap_generation: int
    key_epoch: int
    release_sequence: int
    source_commit: str
    manifest_bytes: bytes
    manifest_sha256: str
    hosts: Dict[str, HostReleaseEntry]
    host_entry: HostReleaseEntry
    active_keys: TrustedKeys
    transition_digests: Tuple[Tuple[int, str], ...] = ()


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ManifestError("Duplicate JSON key")
        obj[key] = val
    return obj


def _reject_nonstandard_constant(token: str) -> Any:
    raise ManifestError("Non-standard JSON constant not allowed")


def strict_json_loads(raw: bytes, *, label: str = "JSON") -> Any:
    """Decode UTF-8 JSON while rejecting duplicate keys and NaN/Infinity."""
    if not isinstance(raw, (bytes, bytearray)):
        raise ManifestError(f"{label} must be bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ManifestError(f"{label} is not valid UTF-8") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonstandard_constant,
        )
    except ManifestError:
        raise
    except (ValueError, RecursionError):
        raise ManifestError(f"Invalid {label}") from None


def _require_dict(val: Any, label: str, *, allowed_keys: Optional[frozenset] = None, required_keys: Optional[frozenset] = None) -> Dict[str, Any]:
    if not isinstance(val, dict):
        raise ManifestError(f"{label} must be a JSON object")
    keys = set(val.keys())
    if required_keys is not None and not required_keys.issubset(keys):
        raise ManifestError(f"{label} is missing required keys")
    if allowed_keys is not None and not keys.issubset(allowed_keys):
        raise ManifestError(f"{label} has unexpected keys")
    return val


def _require_int(val: Any, label: str, *, min_value: Optional[int] = None, max_value: Optional[int] = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ManifestError(f"{label} must be an integer")
    if min_value is not None and val < min_value:
        raise ManifestError(f"{label} must be >= {min_value}")
    if max_value is not None and val > max_value:
        raise ManifestError(f"{label} must be <= {max_value}")
    return val


def _require_str(val: Any, label: str) -> str:
    if not isinstance(val, str) or not val:
        raise ManifestError(f"{label} must be a non-empty string")
    return val


def b64decode_strict(val: Any, label: str, *, expected_len: Optional[int] = None) -> bytes:
    """Decode strict canonical Base64 with exact optional byte-length check."""
    if not isinstance(val, str) or not val:
        raise ManifestError(f"{label} must be a non-empty Base64 string")
    if not val.isascii() or any(ch.isspace() for ch in val):
        raise ManifestError(f"{label} contains non-canonical Base64 characters")
    try:
        raw = base64.b64decode(val.encode("ascii"), validate=True)
    except (ValueError, base64.binascii.Error):  # type: ignore[attr-defined]
        raise ManifestError(f"{label} is not valid Base64") from None
    # Enforce canonical encoding (rejects non-zero unused padding bits).
    if base64.b64encode(raw).decode("ascii") != val:
        raise ManifestError(f"{label} is not canonical Base64")
    if expected_len is not None and len(raw) != expected_len:
        raise ManifestError(f"{label} must be {expected_len} bytes, got {len(raw)}")
    return raw


_SV_LOCK = threading.Lock()


def _load_signature_verify() -> Any:
    """Lazy-import signature_verify from the same directory (works under python -I)."""
    import importlib.util
    import sys

    mod_name = "signature_verify"
    with _SV_LOCK:
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        path = Path(__file__).resolve().parent / "signature_verify.py"
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not locate signature_verify.py at {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(mod_name, None)
            raise
        return module


def verify_dual_signature(
    *,
    domain_preamble: bytes,
    payload_bytes: bytes,
    ed25519_sig: bytes,
    ml_dsa_65_sig: bytes,
    keys: TrustedKeys,
    vendor_dir: Optional[Path] = None,
) -> None:
    """Verify Ed25519 first, then ML-DSA-65, over domain_preamble + payload_bytes.

    Ed25519 runs strictly before ML-DSA-65 so unauthenticated input never
    reaches ML-DSA-65 lattice unpacking.
    """
    sv = _load_signature_verify()
    signing_input = domain_preamble + payload_bytes
    if not sv.verify_ed25519(keys.ed25519_public_key, signing_input, ed25519_sig, vendor_dir=vendor_dir):
        raise ManifestVerificationError("Ed25519 signature verification failed")
    if not sv.verify_ml_dsa_65(keys.ml_dsa_65_public_key, signing_input, ml_dsa_65_sig, vendor_dir=vendor_dir):
        raise ManifestVerificationError("ML-DSA-65 signature verification failed")


def _parse_host_entry(host: str, raw_entry: Any) -> HostReleaseEntry:
    entry = _require_dict(
        raw_entry,
        f"hosts[{host!r}]",
        allowed_keys=_HOST_ENTRY_KEYS,
        required_keys=_HOST_ENTRY_KEYS,
    )
    tree_sha = _require_str(entry["tree_sha"], f"hosts[{host!r}].tree_sha")
    if not _HEX40_RE.fullmatch(tree_sha):
        raise ManifestError(f"hosts[{host!r}].tree_sha must be a 40-char lowercase hex SHA")
    version = _require_str(entry["version"], f"hosts[{host!r}].version")
    if not _VERSION_RE.fullmatch(version):
        raise ManifestError(f"hosts[{host!r}].version is invalid: {version!r}")
    filename = _require_str(entry["archive_filename"], f"hosts[{host!r}].archive_filename")
    if not _ZIP_FILENAME_RE.fullmatch(filename) or ".." in filename:
        raise ManifestError(f"hosts[{host!r}].archive_filename is invalid: {filename!r}")
    size = _require_int(entry["archive_size"], f"hosts[{host!r}].archive_size", min_value=1, max_value=MAX_ARCHIVE_BYTES)
    sha256 = _require_str(entry["archive_sha256"], f"hosts[{host!r}].archive_sha256")
    if not _HEX64_RE.fullmatch(sha256):
        raise ManifestError(f"hosts[{host!r}].archive_sha256 must be a 64-char lowercase hex digest")
    return HostReleaseEntry(
        host=host,
        tree_sha=tree_sha,
        version=version,
        archive_filename=filename,
        archive_size=size,
        archive_sha256=sha256,
    )


def verify_key_transitions(
    transitions: List[Any],
    *,
    root_keys: TrustedKeys,
    expected_product: str = PRODUCT_NAME,
    known_transition_digests: Optional[Dict[int, str]] = None,
    vendor_dir: Optional[Path] = None,
) -> Tuple[TrustedKeys, int, Dict[int, str]]:
    """Verify cumulative numbered key-transition records in sequence.

    Each newly applied transition record is verified under
    ``TRANSITION_DOMAIN_PREAMBLE`` with both old keys (Ed25519 first, then
    ML-DSA-65) and both new keys (Ed25519 first, then ML-DSA-65).

    ``seen_epochs`` tracks all epochs present in the envelope to reject
    duplicates (including skipped historical records), while ``observed``
    records **only** transition digests authenticated during this run so
    unverified skipped records are never learned into trust state.

    Returns ``(active_keys, min_release_seq, observed_transition_digests)``.
    """
    if not isinstance(transitions, list):
        raise ManifestError("key_transitions must be a list")
    if len(transitions) > MAX_KEY_TRANSITIONS:
        raise ManifestError(f"key_transitions exceeds maximum length {MAX_KEY_TRANSITIONS}")

    active = root_keys
    min_release_seq = root_keys.min_release_sequence
    known = dict(known_transition_digests or {})
    seen_epochs: set = set()
    observed: Dict[int, str] = {}
    prev_skipped_to: Optional[int] = None

    for idx, raw_item in enumerate(transitions):
        item = _require_dict(
            raw_item,
            f"key_transitions[{idx}]",
            allowed_keys=_TRANSITION_ITEM_KEYS,
            required_keys=_TRANSITION_ITEM_KEYS,
        )
        record_bytes = b64decode_strict(item["record_b64"], f"key_transitions[{idx}].record_b64")
        if not record_bytes or len(record_bytes) > MAX_TRANSITION_RECORD_BYTES:
            raise ManifestError(f"key_transitions[{idx}] record size is out of bounds")
        record_sha256 = hashlib.sha256(record_bytes).hexdigest()

        old_sigs = _require_dict(
            item["old_signatures"],
            f"key_transitions[{idx}].old_signatures",
            allowed_keys=_SIGNATURE_KEYS,
            required_keys=_SIGNATURE_KEYS,
        )
        old_ed = b64decode_strict(
            old_sigs["ed25519"],
            f"key_transitions[{idx}].old_signatures.ed25519",
            expected_len=ED25519_SIGNATURE_BYTES,
        )
        old_ml = b64decode_strict(
            old_sigs["ml-dsa-65"],
            f"key_transitions[{idx}].old_signatures.ml-dsa-65",
            expected_len=ML_DSA_65_SIGNATURE_BYTES,
        )

        new_sigs = _require_dict(
            item["new_signatures"],
            f"key_transitions[{idx}].new_signatures",
            allowed_keys=_SIGNATURE_KEYS,
            required_keys=_SIGNATURE_KEYS,
        )
        new_ed = b64decode_strict(
            new_sigs["ed25519"],
            f"key_transitions[{idx}].new_signatures.ed25519",
            expected_len=ED25519_SIGNATURE_BYTES,
        )
        new_ml = b64decode_strict(
            new_sigs["ml-dsa-65"],
            f"key_transitions[{idx}].new_signatures.ml-dsa-65",
            expected_len=ML_DSA_65_SIGNATURE_BYTES,
        )

        # Peek at from_key_epoch / to_key_epoch only to skip already-applied
        # historical transitions when starting from a later persisted epoch.
        preview = _require_dict(
            strict_json_loads(record_bytes, label=f"key_transitions[{idx}].record"),
            f"key_transitions[{idx}].record",
            allowed_keys=_TRANSITION_RECORD_KEYS,
            required_keys=_TRANSITION_RECORD_KEYS,
        )
        to_epoch = _require_int(preview["to_key_epoch"], f"key_transitions[{idx}].to_key_epoch", min_value=2)
        from_epoch = _require_int(preview["from_key_epoch"], f"key_transitions[{idx}].from_key_epoch", min_value=1)

        if to_epoch in seen_epochs:
            raise ManifestConflictError(f"Duplicate key transition record for epoch {to_epoch}")
        seen_epochs.add(to_epoch)

        if to_epoch in known and not hmac.compare_digest(known[to_epoch], record_sha256):
            raise ManifestConflictError(
                f"Forked key transition record for epoch {to_epoch}; halting updates"
            )

        if to_epoch <= active.key_epoch:
            # Already superseded by a newer trusted epoch in this generation;
            # validate contiguous numbering relative to the chain sequence and
            # known-digest match, but never persist unverified skipped digests
            # into observed.
            if from_epoch + 1 != to_epoch:
                raise ManifestError(f"Non-contiguous key transition {from_epoch} -> {to_epoch}")
            if prev_skipped_to is not None and from_epoch != prev_skipped_to:
                raise ManifestError(
                    f"Out-of-order skipped key transition {from_epoch} -> {to_epoch}; "
                    f"expected from_epoch {prev_skipped_to}"
                )
            prev_skipped_to = to_epoch
            continue

        if from_epoch != active.key_epoch or to_epoch != active.key_epoch + 1:
            raise ManifestError(
                f"Key transition gap or mismatch: expected {active.key_epoch} -> {active.key_epoch + 1}, "
                f"got {from_epoch} -> {to_epoch}"
            )

        # Verify old_signatures first (Ed25519 then ML-DSA-65) under the
        # transition domain preamble before trusting anything in the record.
        verify_dual_signature(
            domain_preamble=TRANSITION_DOMAIN_PREAMBLE,
            payload_bytes=record_bytes,
            ed25519_sig=old_ed,
            ml_dsa_65_sig=old_ml,
            keys=active,
            vendor_dir=vendor_dir,
        )

        if preview["format"] != TRANSITION_FORMAT:
            raise ManifestError("Unrecognized key transition format")
        if preview["product"] != expected_product:
            raise ManifestError("Key transition product mismatch")
        boot_gen = _require_int(preview["bootstrap_generation"], f"key_transitions[{idx}].bootstrap_generation", min_value=1)
        if boot_gen != active.bootstrap_generation:
            raise ManifestError(
                f"Key transition bootstrap_generation {boot_gen} != pinned {active.bootstrap_generation}"
            )
        not_before = _require_int(preview["not_before_release_seq"], f"key_transitions[{idx}].not_before_release_seq", min_value=1)
        if not_before < min_release_seq:
            raise ManifestError(
                f"Key transition not_before_release_seq {not_before} < previous floor {min_release_seq}"
            )

        raw_new = _require_dict(
            preview["new_keys"],
            f"key_transitions[{idx}].new_keys",
            allowed_keys=_TRANSITION_NEW_KEY_KEYS,
            required_keys=_TRANSITION_NEW_KEY_KEYS,
        )
        new_ed_pub = b64decode_strict(
            raw_new["ed25519_public_key_b64"],
            f"key_transitions[{idx}].new_keys.ed25519_public_key_b64",
            expected_len=ED25519_PUBLIC_KEY_BYTES,
        )
        new_ml_pub = b64decode_strict(
            raw_new["ml_dsa_65_public_key_b64"],
            f"key_transitions[{idx}].new_keys.ml_dsa_65_public_key_b64",
            expected_len=ML_DSA_65_PUBLIC_KEY_BYTES,
        )
        next_floor = max(min_release_seq, not_before)
        candidate = TrustedKeys(
            bootstrap_generation=boot_gen,
            key_epoch=to_epoch,
            ed25519_public_key=new_ed_pub,
            ml_dsa_65_public_key=new_ml_pub,
            min_release_sequence=next_floor,
        )

        # Verify new_signatures (proof of possession by both new keys).
        verify_dual_signature(
            domain_preamble=TRANSITION_DOMAIN_PREAMBLE,
            payload_bytes=record_bytes,
            ed25519_sig=new_ed,
            ml_dsa_65_sig=new_ml,
            keys=candidate,
            vendor_dir=vendor_dir,
        )

        active = candidate
        min_release_seq = next_floor
        observed[to_epoch] = record_sha256

    return active, min_release_seq, observed


def verify_release_envelope(
    raw_envelope: bytes,
    *,
    host: str,
    trusted_keys: TrustedKeys,
    expected_product: str = PRODUCT_NAME,
    expected_channel: str = DEFAULT_CHANNEL,
    known_transition_digests: Optional[Dict[int, str]] = None,
    vendor_dir: Optional[Path] = None,
) -> VerifiedRelease:
    """Verify a bounded token-usage-release.json envelope and return a candidate.

    Unverified metadata can never choose keys, invoke ML-DSA-65 unpacking
    before Ed25519 succeeds, or be parsed as a manifest.
    """
    if host not in KNOWN_HOSTS:
        raise ManifestError(f"Unknown host {host!r}; expected one of {KNOWN_HOSTS}")
    if not isinstance(raw_envelope, (bytes, bytearray)):
        raise ManifestError("Release envelope must be bytes")
    if len(raw_envelope) > MAX_ENVELOPE_BYTES:
        raise ManifestError(f"Release envelope exceeds {MAX_ENVELOPE_BYTES} bytes")

    envelope = _require_dict(
        strict_json_loads(bytes(raw_envelope), label="release envelope"),
        "release envelope",
        allowed_keys=_ENVELOPE_KEYS,
        required_keys=_ENVELOPE_KEYS,
    )
    if envelope["format"] != ENVELOPE_FORMAT:
        raise ManifestError("Unrecognized release envelope format")

    transitions = envelope["key_transitions"]
    if not isinstance(transitions, list):
        raise ManifestError("key_transitions must be a list")

    active_keys, min_release_seq, observed_transitions = verify_key_transitions(
        transitions,
        root_keys=trusted_keys,
        expected_product=expected_product,
        known_transition_digests=known_transition_digests,
        vendor_dir=vendor_dir,
    )

    manifest_bytes = b64decode_strict(envelope["manifest_b64"], "manifest_b64")
    if not manifest_bytes or len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"Decoded manifest size {len(manifest_bytes)} is out of bounds")

    sigs = _require_dict(
        envelope["signatures"],
        "signatures",
        allowed_keys=_SIGNATURE_KEYS,
        required_keys=_SIGNATURE_KEYS,
    )
    ed_sig = b64decode_strict(sigs["ed25519"], "signatures.ed25519", expected_len=ED25519_SIGNATURE_BYTES)
    ml_sig = b64decode_strict(sigs["ml-dsa-65"], "signatures.ml-dsa-65", expected_len=ML_DSA_65_SIGNATURE_BYTES)

    # Verify both signatures (Ed25519 first, ML-DSA-65 second) over the exact
    # unmodified manifest bytes before parsing manifest JSON.
    verify_dual_signature(
        domain_preamble=RELEASE_DOMAIN_PREAMBLE,
        payload_bytes=manifest_bytes,
        ed25519_sig=ed_sig,
        ml_dsa_65_sig=ml_sig,
        keys=active_keys,
        vendor_dir=vendor_dir,
    )

    manifest = _require_dict(
        strict_json_loads(manifest_bytes, label="release manifest"),
        "release manifest",
        allowed_keys=_MANIFEST_KEYS,
        required_keys=_MANIFEST_KEYS,
    )
    if manifest["format"] != MANIFEST_FORMAT:
        raise ManifestError(f"Unrecognized release manifest format: {manifest['format']!r}")
    if manifest["product"] != expected_product:
        raise ManifestError(f"Manifest product {manifest['product']!r} != {expected_product!r}")
    if manifest["channel"] != expected_channel:
        raise ManifestError(f"Manifest channel {manifest['channel']!r} != {expected_channel!r}")

    boot_gen = _require_int(manifest["bootstrap_generation"], "bootstrap_generation", min_value=1)
    if boot_gen != active_keys.bootstrap_generation:
        raise ManifestError(
            f"Manifest bootstrap_generation {boot_gen} != pinned {active_keys.bootstrap_generation}"
        )
    key_epoch = _require_int(manifest["key_epoch"], "key_epoch", min_value=1)
    if key_epoch != active_keys.key_epoch:
        raise ManifestError(f"Manifest key_epoch {key_epoch} != active {active_keys.key_epoch}")

    release_seq = _require_int(manifest["release_sequence"], "release_sequence", min_value=1)
    effective_floor = max(trusted_keys.min_release_sequence, min_release_seq)
    if release_seq < effective_floor:
        raise ManifestError(
            f"Manifest release_sequence {release_seq} < minimum {effective_floor}"
        )
    source_commit = _require_str(manifest["source_commit"], "source_commit")
    if not _HEX40_RE.fullmatch(source_commit):
        raise ManifestError("source_commit must be a 40-char lowercase hex SHA")

    expected_tx_sha = _require_str(manifest["transitions_sha256"], "transitions_sha256")
    if not _HEX64_RE.fullmatch(expected_tx_sha):
        raise ManifestError("transitions_sha256 must be a 64-char lowercase hex digest")
    record_bytes_list: List[bytes] = []
    for item in transitions:
        item_dict = _require_dict(item, "key_transitions[]")
        if "record_b64" not in item_dict:
            raise ManifestError("key_transitions[] is missing record_b64")
        record_bytes_list.append(b64decode_strict(item_dict["record_b64"], "key_transitions[].record_b64"))
    actual_tx_sha = compute_transitions_sha256(record_bytes_list)
    if not hmac.compare_digest(actual_tx_sha, expected_tx_sha):
        raise ManifestError("transitions_sha256 does not match envelope key_transitions")

    raw_hosts = _require_dict(
        manifest["hosts"],
        "hosts",
        allowed_keys=frozenset(KNOWN_HOSTS),
        required_keys=frozenset(KNOWN_HOSTS),
    )
    parsed_hosts: Dict[str, HostReleaseEntry] = {}
    for h in KNOWN_HOSTS:
        parsed_hosts[h] = _parse_host_entry(h, raw_hosts[h])

    return VerifiedRelease(
        product=expected_product,
        channel=expected_channel,
        bootstrap_generation=boot_gen,
        key_epoch=key_epoch,
        release_sequence=release_seq,
        source_commit=source_commit,
        manifest_bytes=manifest_bytes,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        hosts=parsed_hosts,
        host_entry=parsed_hosts[host],
        active_keys=active_keys,
        transition_digests=tuple(sorted(observed_transitions.items())),
    )
