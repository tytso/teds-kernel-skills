#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Hardened cross-process persistence for verified release history.

This module is shared byte-for-byte across the Antigravity, Claude Code, and
Codex variants of token-usage.

Stores the highest authenticated release sequence, ``bootstrap_generation``,
``key_epoch``, and manifest digest separately from the installed version and
temporary ``status.json``, scoped by profile (via state_dir), host, and channel
across mirrors.

Invariants:
* Never silently resets trust on corrupt, unreadable, symlinked, hard-linked,
  or permission-violating state.
* Distinguishes a missing trust file (first trusted installation) from an
  unreadable or corrupt one (fail closed with TrustStateError).
* Uses O_NOFOLLOW, st_nlink == 1, 0600 permissions inside a 0700 user-owned
  directory, atomic write + fsync + os.replace, and portable cross-process
  file locking (fcntl on Unix, msvcrt on Windows).
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

TRUST_STATE_FORMAT = "token-usage-trust-state-v1"
MAX_TRUST_STATE_BYTES = 256 * 1024
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class TrustStateError(RuntimeError):
    """Raised when trust state is unreadable, corrupt, or fails safety checks."""


class TrustRollbackError(TrustStateError):
    """Raised when a candidate release attempts to roll back sequence, generation, or key epoch."""


class TrustConflictError(TrustStateError):
    """Raised when two different signed manifests claim the same release sequence."""


@dataclass(frozen=True)
class TrustRecord:
    """Persisted trust state for one (profile, host, channel)."""

    host: str
    channel: str
    bootstrap_generation: int
    current_key_epoch: int
    highest_release_sequence: int
    manifest_sha256: str
    last_observed_host_version: str
    active_ed25519_public_key_b64: Optional[str] = None
    active_ml_dsa_65_public_key_b64: Optional[str] = None
    transition_digests: Tuple[Tuple[int, str], ...] = ()
    last_transition_floor: Optional[int] = None
    conflict: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ObservationOutcome:
    """Result of evaluating and persisting a verified release candidate."""

    record: TrustRecord
    advanced: bool
    is_retry: bool
    should_install: bool


_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_REPARSE_TAG_SYMLINK = 0xA000000C
_KNOWN_LEGACY_UPDATE_FILES = frozenset(
    {"status.json", "update.log", "update.log.1", ".update.lock", "release-trust.json"}
)


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return tag in (_REPARSE_TAG_MOUNT_POINT, _REPARSE_TAG_SYMLINK)


def _env_or_os(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return env if env is not None else os.environ


def _home_from_env(environ: Mapping[str, str]) -> Path:
    for key in ("HOME", "USERPROFILE"):
        val = (environ.get(key) or "").strip()
        if val:
            return Path(val)
    return Path.home()


def _is_legacy_default_update_dir(sdir: Path, env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only for an unredirected, non-explicit host-default update directory."""
    environ = _env_or_os(env)
    if (environ.get("_TOKEN_USAGE_UPDATE_STATE_DIR_EXPLICIT") or "").strip() == "1":
        return False
    su = _load_self_update()
    home = _home_from_env(environ)
    candidates: List[Path] = [
        home / ".gemini" / "config" / "token-usage" / "update",
        home / ".gemini" / "config" / "token-usage-update",
    ]
    claude_cfg = su._validated_dir_path((environ.get("CLAUDE_CONFIG_DIR") or "").strip(), environ) or (home / ".claude")
    candidates.append(claude_cfg / "plugins" / "data" / "token-usage-teds-token-usage" / "update")
    claude_data = su._validated_dir_path((environ.get("CLAUDE_PLUGIN_DATA") or "").strip(), environ)
    if claude_data is not None:
        candidates.append(claude_data / "update")
    codex_home = su._validated_dir_path((environ.get("CODEX_HOME") or "").strip(), environ) or (home / ".codex")
    candidates.append(codex_home / "plugins" / "data" / "token-usage" / "update")
    for key in ("TOKEN_USAGE_PLUGIN_DATA", "PLUGIN_DATA"):
        pdata = su._validated_dir_path((environ.get(key) or "").strip(), environ)
        if pdata is not None:
            candidates.append(pdata / "update")
    try:
        sdir_norm = os.path.normcase(os.path.abspath(str(sdir)))
        sdir_res = sdir.resolve()
    except OSError:
        return False
    for cand in candidates:
        try:
            cand_norm = os.path.normcase(os.path.abspath(str(cand)))
            if sdir_norm == cand_norm and sdir_res == cand.resolve():
                return True
        except OSError:
            continue
    return False


def _legacy_dir_has_safe_contents(sdir: Path) -> bool:
    try:
        with os.scandir(sdir) as it:
            for entry in it:
                name = entry.name
                try:
                    est = os.lstat(entry.path)
                except OSError:
                    return False
                if _is_reparse_or_symlink(est):
                    return False
                if name in _KNOWN_LEGACY_UPDATE_FILES:
                    continue
                if name.startswith("update-") and stat.S_ISDIR(est.st_mode):
                    continue
                if name.startswith(("status.json.", "release-trust.json.")) and name.endswith(".tmp"):
                    continue
                return False
    except OSError:
        return False
    return True


def _maybe_migrate_legacy_default_dir(sdir: Path, st: os.stat_result, env: Optional[Mapping[str, str]] = None) -> bool:
    """Safely tighten a legacy 0755 user-owned default update directory to 0700."""
    if not hasattr(os, "getuid") or not hasattr(os, "fchmod"):
        return False
    if st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
        return False
    if not _is_legacy_default_update_dir(sdir, env):
        return False
    if not _legacy_dir_has_safe_contents(sdir):
        return False
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(sdir), flags)
    except OSError:
        return False
    try:
        fst = os.fstat(fd)
        if _is_reparse_or_symlink(fst) or not stat.S_ISDIR(fst.st_mode):
            return False
        if fst.st_dev != st.st_dev or fst.st_ino != st.st_ino:
            return False
        if fst.st_uid != os.getuid() or (fst.st_mode & 0o022) != 0:
            return False
        os.fchmod(fd, 0o700)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _validate_parent_dir(
    sdir: Path,
    *,
    allow_missing: bool,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Validate an existing trust state directory.

    Migrates only a real, user-owned, unredirected legacy default directory
    with known safe contents and no group/world write bits (``mode & 0o022 == 0``)
    to ``0700`` via ``O_DIRECTORY | O_NOFOLLOW`` + ``fchmod``. Explicit user
    overrides are never silently chmod'd and fail closed with a ``chmod 700``
    diagnostic.
    """
    try:
        st = os.lstat(sdir)
    except FileNotFoundError:
        if allow_missing:
            return False
        raise TrustStateError(f"Trust state directory does not exist: {sdir}") from None
    except OSError as exc:
        raise TrustStateError(f"Could not inspect trust directory {sdir}: {exc}") from None

    if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
        raise TrustStateError(f"Trust state directory {sdir} must be a real directory (not a symlink or junction)")
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid():
            raise TrustStateError(f"Trust state directory {sdir} is not owned by the current user")
        if (st.st_mode & 0o077) != 0:
            if not _maybe_migrate_legacy_default_dir(sdir, st, env=env):
                raise TrustStateError(
                    f"Trust state directory {sdir} has unsafe permissions ({oct(st.st_mode & 0o777)}); "
                    f"refusing to modify it. Fix with: chmod 700 {sdir}"
                )
    return True


def _ensure_secure_dir(sdir: Path, *, env: Optional[Mapping[str, str]] = None) -> None:
    """Ensure sdir exists, is not a symlink/junction, is user-owned, and is 0700 on POSIX.

    If sdir does not yet exist, creates it atomically with mode 0700 (via
    ``os.mkdir`` so concurrent threads/processes never observe a temporary
    0755 directory). Tightens only real, user-owned, unredirected legacy
    default directories with safe contents and no group/world write bits;
    explicit overrides with unsafe permissions fail closed.
    """
    if _validate_parent_dir(sdir, allow_missing=True, env=env):
        return
    try:
        sdir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(str(sdir), 0o700)
        except FileExistsError:
            pass
    except OSError as exc:
        raise TrustStateError(f"Could not create secure trust directory {sdir}: {exc}") from None
    _validate_parent_dir(sdir, allow_missing=False, env=env)


def _read_hardened_file(path: Path, *, env: Optional[Mapping[str, str]] = None) -> Optional[bytes]:
    """Read path with parent checks, O_NOFOLLOW, regular-file, st_nlink == 1, owner, and 0600 checks.

    Returns None ONLY when the file (or its parent directory) does not exist.
    All other failures raise TrustStateError.
    """
    if not _validate_parent_dir(path.parent, allow_missing=True, env=env):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TrustStateError(f"Could not open trust state {path}: {exc}") from None

    try:
        st = os.fstat(fd)
        if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
            raise TrustStateError(f"Trust state {path} is not a regular file")
        if st.st_nlink != 1:
            raise TrustStateError(f"Trust state {path} has hard links (st_nlink={st.st_nlink})")
        if hasattr(os, "getuid"):
            if st.st_uid != os.getuid():
                raise TrustStateError(f"Trust state {path} is not owned by the current user")
            if (st.st_mode & 0o077) != 0:
                raise TrustStateError(f"Trust state {path} has unsafe permissions ({oct(st.st_mode & 0o777)})")
        if st.st_size > MAX_TRUST_STATE_BYTES:
            raise TrustStateError(f"Trust state {path} exceeds {MAX_TRUST_STATE_BYTES} bytes")
        chunks = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_TRUST_STATE_BYTES:
                raise TrustStateError(f"Trust state {path} exceeds {MAX_TRUST_STATE_BYTES} bytes")
            chunks.append(buf)
        return b"".join(chunks)
    except TrustStateError:
        raise
    except OSError as exc:
        raise TrustStateError(f"Could not read trust state {path}: {exc}") from None
    finally:
        os.close(fd)


def _write_hardened_atomic(path: Path, payload: bytes, *, env: Optional[Mapping[str, str]] = None) -> None:
    """Atomically write payload to path with 0600 mode, O_NOFOLLOW, fsync, and replace."""
    _ensure_secure_dir(path.parent, env=env)
    # Refuse if destination already exists as a symlink or hard link.
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise TrustStateError(f"Could not stat trust state {path}: {exc}") from None
    if existing is not None:
        if _is_reparse_or_symlink(existing) or not stat.S_ISREG(existing.st_mode):
            raise TrustStateError(f"Refusing to replace non-regular trust state {path}")
        if existing.st_nlink != 1:
            raise TrustStateError(f"Refusing to replace hard-linked trust state {path}")

    tmp_path: Optional[Path] = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        raise TrustStateError(f"Could not write trust state {path}: {exc}") from None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _validate_int(val: Any, name: str, min_val: int = 1) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
        raise TrustStateError(f"Corrupt trust state field {name!r}")
    return val


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise TrustStateError(f"Duplicate JSON key in trust state: {key!r}")
        obj[key] = val
    return obj


def _reject_nonstandard_constant(token: str) -> Any:
    raise TrustStateError(f"Non-standard JSON constant in trust state: {token!r}")


def _parse_store(raw: bytes) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonstandard_constant,
        )
    except TrustStateError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise TrustStateError(f"Corrupt trust state JSON: {exc}") from None
    if not isinstance(data, dict) or data.get("format") != TRUST_STATE_FORMAT:
        raise TrustStateError("Unrecognized or corrupt trust state format")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        raise TrustStateError("Corrupt trust state entries map")
    return entries


def _entry_to_record(key: str, entry: Any) -> TrustRecord:
    if not isinstance(entry, dict):
        raise TrustStateError(f"Corrupt trust state entry {key!r}")
    host = entry.get("host")
    channel = entry.get("channel")
    if not isinstance(host, str) or not host or not isinstance(channel, str) or not channel:
        raise TrustStateError(f"Corrupt host/channel in trust state entry {key!r}")
    expected_key = _scope_key(host, channel)
    if key != expected_key:
        raise TrustStateError(
            f"Trust state entry key {key!r} does not match scope {expected_key!r}"
        )
    boot_gen = _validate_int(entry.get("bootstrap_generation"), "bootstrap_generation", 1)
    key_epoch = _validate_int(entry.get("current_key_epoch"), "current_key_epoch", 1)
    seq = _validate_int(entry.get("highest_release_sequence"), "highest_release_sequence", 0)
    digest = entry.get("manifest_sha256")
    if not isinstance(digest, str):
        raise TrustStateError("Corrupt manifest_sha256 in trust state")
    if seq == 0:
        if digest != "":
            raise TrustStateError("Impossible trust state: non-empty manifest_sha256 with sequence 0")
    elif not _HEX64_RE.fullmatch(digest):
        raise TrustStateError("Corrupt manifest_sha256 in trust state")
    ver = entry.get("last_observed_host_version", "")
    if not isinstance(ver, str):
        raise TrustStateError("Corrupt last_observed_host_version in trust state")
    ed_b64 = entry.get("active_ed25519_public_key_b64")
    ml_b64 = entry.get("active_ml_dsa_65_public_key_b64")
    if ed_b64 is not None and not isinstance(ed_b64, str):
        raise TrustStateError("Corrupt active_ed25519_public_key_b64 in trust state")
    if ml_b64 is not None and not isinstance(ml_b64, str):
        raise TrustStateError("Corrupt active_ml_dsa_65_public_key_b64 in trust state")
    raw_td = entry.get("transition_digests")
    if raw_td is None:
        raw_td = {}
    if not isinstance(raw_td, dict):
        raise TrustStateError("Corrupt transition_digests in trust state")
    td_items = []
    for k, v in raw_td.items():
        if (
            not isinstance(k, str)
            or not k.isdigit()
            or int(k) < 1
            or str(int(k)) != k
            or not isinstance(v, str)
            or not _HEX64_RE.fullmatch(v)
        ):
            raise TrustStateError("Corrupt transition_digests entry in trust state")
        td_items.append((int(k), v))
    td_items.sort()
    raw_ltf = entry.get("last_transition_floor")
    last_transition_floor: Optional[int] = None
    if raw_ltf is not None:
        last_transition_floor = _validate_int(raw_ltf, "last_transition_floor", 1)
    raw_conflict = entry.get("conflict")
    if raw_conflict is not None:
        if (
            not isinstance(raw_conflict, dict)
            or raw_conflict.get("kind") not in ("manifest_collision", "key_fork")
            or not isinstance(raw_conflict.get("reason"), str)
        ):
            raise TrustStateError("Corrupt conflict entry in trust state")
    return TrustRecord(
        host=host,
        channel=channel,
        bootstrap_generation=boot_gen,
        current_key_epoch=key_epoch,
        highest_release_sequence=seq,
        manifest_sha256=digest,
        last_observed_host_version=ver,
        active_ed25519_public_key_b64=ed_b64,
        active_ml_dsa_65_public_key_b64=ml_b64,
        transition_digests=tuple(td_items),
        last_transition_floor=last_transition_floor,
        conflict=dict(raw_conflict) if raw_conflict is not None else None,
    )


def _record_to_entry(rec: TrustRecord) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "host": rec.host,
        "channel": rec.channel,
        "bootstrap_generation": rec.bootstrap_generation,
        "current_key_epoch": rec.current_key_epoch,
        "highest_release_sequence": rec.highest_release_sequence,
        "manifest_sha256": rec.manifest_sha256,
        "last_observed_host_version": rec.last_observed_host_version,
    }
    if rec.active_ed25519_public_key_b64 is not None:
        out["active_ed25519_public_key_b64"] = rec.active_ed25519_public_key_b64
    if rec.active_ml_dsa_65_public_key_b64 is not None:
        out["active_ml_dsa_65_public_key_b64"] = rec.active_ml_dsa_65_public_key_b64
    if rec.transition_digests:
        out["transition_digests"] = {str(k): v for k, v in rec.transition_digests}
    if rec.last_transition_floor is not None:
        out["last_transition_floor"] = rec.last_transition_floor
    if rec.conflict is not None:
        out["conflict"] = dict(rec.conflict)
    return out


def _scope_key(host: str, channel: str) -> str:
    return f"{host}:{channel}"


def read_trust_record(
    trust_path: Path,
    *,
    host: str,
    channel: str = "stable",
    env: Optional[Mapping[str, str]] = None,
) -> Optional[TrustRecord]:
    """Read the persisted TrustRecord for (host, channel), or None if absent."""
    raw = _read_hardened_file(trust_path, env=env)
    if raw is None:
        return None
    entries = _parse_store(raw)
    key = _scope_key(host, channel)
    if key not in entries:
        return None
    return _entry_to_record(key, entries[key])


_LOAD_SU_LOCK = threading.RLock()


def _load_self_update() -> Any:
    import importlib.util
    import sys

    with _LOAD_SU_LOCK:
        existing = sys.modules.get("self_update")
        if existing is not None:
            return existing
        path = Path(__file__).resolve().parent / "self_update.py"
        spec = importlib.util.spec_from_file_location("self_update", str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not locate self_update.py at {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["self_update"] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop("self_update", None)
            raise
        return mod


def _decode_persisted_pubkey(b64_val: str, label: str, expected_len: int) -> bytes:
    """Strictly decode a persisted Base64 public key, wrapping errors as TrustStateError."""
    if not isinstance(b64_val, str) or not b64_val or not b64_val.isascii() or any(ch.isspace() for ch in b64_val):
        raise TrustStateError(f"Corrupt persisted {label}")
    try:
        raw = base64.b64decode(b64_val.encode("ascii"), validate=True)
    except Exception as exc:
        raise TrustStateError(f"Corrupt persisted {label}: {exc}") from None
    if base64.b64encode(raw).decode("ascii") != b64_val or len(raw) != expected_len:
        raise TrustStateError(f"Corrupt persisted {label} length or encoding")
    return raw


def resolve_starting_keys(baked_root_keys: Any, trust_record: Optional[TrustRecord]) -> Tuple[Any, Dict[int, str]]:
    """Resolve active TrustedKeys and known transition digests from baked keys + persisted trust.

    * First install (no trust_record): start from baked_root_keys.
    * Higher baked bootstrap_generation (manual thunk.org recovery): supersede
      the old key epoch and transition chain while retaining the strongest
      sequence floor (never resetting highest_release_sequence).
    * Lower baked bootstrap_generation: reject downgrade.
    * Same bootstrap_generation with a higher persisted current_key_epoch:
      use persisted active keys so retired epochs can never resume authority.
    """
    if trust_record is None:
        return baked_root_keys, {}
    if baked_root_keys.bootstrap_generation < trust_record.bootstrap_generation:
        raise TrustRollbackError(
            f"Refusing downgrade to older bootstrap_generation "
            f"({baked_root_keys.bootstrap_generation} < {trust_record.bootstrap_generation})"
        )
    # Keep transition floor separate from highest_release_sequence so delayed
    # key rotations (not_before_release_seq <= highest_release_sequence) and
    # authenticated lag reporting work without weakening rollback enforcement
    # inside observe_verified_release().
    baked_floor = max(getattr(baked_root_keys, "min_release_sequence", 1), 1)
    if baked_root_keys.bootstrap_generation > trust_record.bootstrap_generation:
        recov = type(baked_root_keys)(
            bootstrap_generation=baked_root_keys.bootstrap_generation,
            key_epoch=baked_root_keys.key_epoch,
            ed25519_public_key=baked_root_keys.ed25519_public_key,
            ml_dsa_65_public_key=baked_root_keys.ml_dsa_65_public_key,
            min_release_sequence=baked_floor,
        )
        return recov, {}
    transition_floor = max(baked_floor, trust_record.last_transition_floor or 0)
    known_digests = dict(trust_record.transition_digests)
    if trust_record.current_key_epoch > baked_root_keys.key_epoch:
        if not trust_record.active_ed25519_public_key_b64 or not trust_record.active_ml_dsa_65_public_key_b64:
            raise TrustStateError("Persisted trust state is missing active public keys for advanced key_epoch")
        ed_pub = _decode_persisted_pubkey(
            trust_record.active_ed25519_public_key_b64, "Ed25519 public key", 32
        )
        ml_pub = _decode_persisted_pubkey(
            trust_record.active_ml_dsa_65_public_key_b64, "ML-DSA-65 public key", 1952
        )
        try:
            active = type(baked_root_keys)(
                bootstrap_generation=trust_record.bootstrap_generation,
                key_epoch=trust_record.current_key_epoch,
                ed25519_public_key=ed_pub,
                ml_dsa_65_public_key=ml_pub,
                min_release_sequence=transition_floor,
            )
        except ValueError as exc:
            raise TrustStateError(f"Corrupt persisted active keys: {exc}") from None
        return active, known_digests
    carried = type(baked_root_keys)(
        bootstrap_generation=baked_root_keys.bootstrap_generation,
        key_epoch=baked_root_keys.key_epoch,
        ed25519_public_key=baked_root_keys.ed25519_public_key,
        ml_dsa_65_public_key=baked_root_keys.ml_dsa_65_public_key,
        min_release_sequence=transition_floor,
    )
    return carried, known_digests


def enroll_bootstrap_generation(
    trust_path: Path,
    baked_root_keys: Any,
    *,
    host: str,
    channel: str = "stable",
    lock_timeout: float = 1.5,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Atomically enroll a higher baked bootstrap_generation offline.

    Fast-paths lock-free when ``baked == existing`` (or ``baked == 1`` and the
    file/entry is absent), avoiding lock-file creation and verifier imports on
    ordinary startups. When ``baked > 1`` and no entry exists yet, creates a
    generation-only record (``highest_release_sequence=0``,
    ``manifest_sha256=""``). When an entry exists and ``baked > existing``,
    preserves ``highest_release_sequence`` and ``manifest_sha256`` while
    retiring superseded transition history and conflicts.
    """
    baked_gen = baked_root_keys.bootstrap_generation
    key = _scope_key(host, channel)

    # Lock-free fast path for normal startup.
    raw_fast = _read_hardened_file(trust_path, env=env)
    if raw_fast is None:
        if baked_gen <= 1:
            return False
    else:
        entries_fast = _parse_store(raw_fast)
        if key not in entries_fast:
            if baked_gen <= 1:
                return False
        else:
            existing_fast = _entry_to_record(key, entries_fast[key])
            if baked_gen < existing_fast.bootstrap_generation:
                raise TrustRollbackError(
                    f"Refusing downgrade to older bootstrap_generation "
                    f"({baked_gen} < {existing_fast.bootstrap_generation})"
                )
            if baked_gen == existing_fast.bootstrap_generation:
                return False

    su = _load_self_update()
    _ensure_secure_dir(trust_path.parent, env=env)
    with su._start_lock(trust_path.parent, timeout=lock_timeout):
        raw = _read_hardened_file(trust_path, env=env)
        entries: Dict[str, Dict[str, Any]] = {} if raw is None else _parse_store(raw)
        existing = _entry_to_record(key, entries[key]) if key in entries else None
        if existing is None:
            if baked_gen <= 1:
                return False
            rec = TrustRecord(
                host=host,
                channel=channel,
                bootstrap_generation=baked_gen,
                current_key_epoch=baked_root_keys.key_epoch,
                highest_release_sequence=0,
                manifest_sha256="",
                last_observed_host_version="",
                active_ed25519_public_key_b64=base64.b64encode(
                    baked_root_keys.ed25519_public_key
                ).decode("ascii"),
                active_ml_dsa_65_public_key_b64=base64.b64encode(
                    baked_root_keys.ml_dsa_65_public_key
                ).decode("ascii"),
                transition_digests=(),
                last_transition_floor=None,
                conflict=None,
            )
        else:
            if baked_gen < existing.bootstrap_generation:
                raise TrustRollbackError(
                    f"Refusing downgrade to older bootstrap_generation "
                    f"({baked_gen} < {existing.bootstrap_generation})"
                )
            if baked_gen == existing.bootstrap_generation:
                return False
            rec = TrustRecord(
                host=host,
                channel=channel,
                bootstrap_generation=baked_gen,
                current_key_epoch=baked_root_keys.key_epoch,
                highest_release_sequence=existing.highest_release_sequence,
                manifest_sha256=existing.manifest_sha256,
                last_observed_host_version=existing.last_observed_host_version,
                active_ed25519_public_key_b64=base64.b64encode(
                    baked_root_keys.ed25519_public_key
                ).decode("ascii"),
                active_ml_dsa_65_public_key_b64=base64.b64encode(
                    baked_root_keys.ml_dsa_65_public_key
                ).decode("ascii"),
                transition_digests=(),
                last_transition_floor=None,
                conflict=None,
            )
        entries[key] = _record_to_entry(rec)
        payload = (
            json.dumps({"format": TRUST_STATE_FORMAT, "entries": entries}, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _write_hardened_atomic(trust_path, payload, env=env)
        return True


def _merge_conflict(
    existing: Optional[Dict[str, Any]],
    incoming: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge conflicts monotonically: never let manifest_collision downgrade key_fork."""
    if existing is None:
        return dict(incoming)
    ex_kind = existing.get("kind")
    in_kind = incoming.get("kind")
    ex_seq = existing.get("sequence") if isinstance(existing.get("sequence"), int) else None
    in_seq = incoming.get("sequence") if isinstance(incoming.get("sequence"), int) else None
    max_seq = max(s for s in (ex_seq, in_seq) if s is not None) if (ex_seq is not None or in_seq is not None) else None
    if ex_kind == "key_fork" and in_kind != "key_fork":
        merged = dict(existing)
        if max_seq is not None:
            merged["sequence"] = max_seq
        return merged
    if in_kind == "key_fork" and ex_kind != "key_fork":
        merged = dict(incoming)
        if max_seq is not None:
            merged["sequence"] = max_seq
        return merged
    merged = dict(incoming if (in_seq or 0) >= (ex_seq or 0) else existing)
    if max_seq is not None:
        merged["sequence"] = max_seq
    return merged


def record_conflict(
    trust_path: Path,
    *,
    host: str,
    channel: str = "stable",
    kind: str,
    reason: str,
    sequence: Optional[int] = None,
    bootstrap_generation: int = 1,
    key_epoch: int = 1,
    active_keys: Optional[Any] = None,
    lock_timeout: float = 1.5,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Persist an authenticated conflict under lock (key_fork or manifest_collision).

    Call ONLY for cryptographically verified conflicts, never for unverified or
    incomplete network responses. Merges conflicts so ``key_fork`` is never
    overwritten by ``manifest_collision``, retains the highest collision
    sequence, rejects stale-generation writers, and never stores an advanced
    ``current_key_epoch`` on a fresh profile without authenticated active keys.
    """
    if kind not in ("manifest_collision", "key_fork"):
        raise ValueError(f"Unsupported conflict kind: {kind!r}")
    su = _load_self_update()
    key = _scope_key(host, channel)
    _ensure_secure_dir(trust_path.parent, env=env)
    with su._start_lock(trust_path.parent, timeout=lock_timeout):
        raw = _read_hardened_file(trust_path, env=env)
        entries: Dict[str, Dict[str, Any]] = {} if raw is None else _parse_store(raw)
        existing = _entry_to_record(key, entries[key]) if key in entries else None
        conflict_doc: Dict[str, Any] = {"kind": kind, "reason": reason[:400]}
        if sequence is not None:
            conflict_doc["sequence"] = int(sequence)
        if existing is None:
            has_keys = active_keys is not None and hasattr(active_keys, "ed25519_public_key") and hasattr(active_keys, "ml_dsa_65_public_key")
            stored_epoch = key_epoch if (key_epoch <= 1 or has_keys) else 1
            ed_b64 = base64.b64encode(active_keys.ed25519_public_key).decode("ascii") if has_keys else None
            ml_b64 = base64.b64encode(active_keys.ml_dsa_65_public_key).decode("ascii") if has_keys else None
            rec = TrustRecord(
                host=host,
                channel=channel,
                bootstrap_generation=bootstrap_generation,
                current_key_epoch=stored_epoch,
                highest_release_sequence=0,
                manifest_sha256="",
                last_observed_host_version="",
                active_ed25519_public_key_b64=ed_b64,
                active_ml_dsa_65_public_key_b64=ml_b64,
                conflict=conflict_doc,
            )
        else:
            if bootstrap_generation < existing.bootstrap_generation:
                raise TrustRollbackError(
                    f"Refusing conflict write from stale bootstrap_generation "
                    f"({bootstrap_generation} < {existing.bootstrap_generation})"
                )
            merged_conflict = _merge_conflict(
                existing.conflict if bootstrap_generation == existing.bootstrap_generation else None,
                conflict_doc,
            )
            rec = TrustRecord(
                host=existing.host,
                channel=existing.channel,
                bootstrap_generation=existing.bootstrap_generation,
                current_key_epoch=existing.current_key_epoch,
                highest_release_sequence=existing.highest_release_sequence,
                manifest_sha256=existing.manifest_sha256,
                last_observed_host_version=existing.last_observed_host_version,
                active_ed25519_public_key_b64=existing.active_ed25519_public_key_b64,
                active_ml_dsa_65_public_key_b64=existing.active_ml_dsa_65_public_key_b64,
                transition_digests=existing.transition_digests,
                last_transition_floor=existing.last_transition_floor,
                conflict=merged_conflict,
            )
        entries[key] = _record_to_entry(rec)
        payload = (
            json.dumps({"format": TRUST_STATE_FORMAT, "entries": entries}, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _write_hardened_atomic(trust_path, payload, env=env)


def observe_verified_release_locked(
    trust_path: Path,
    verified_release: Any,
    *,
    installed_version: Optional[str] = None,
    transition_digests: Optional[Mapping[int, str]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> ObservationOutcome:
    """Validate rollback/conflict invariants and persist trust state while lock is held.

    Callers MUST already hold ``self_update._start_lock(trust_path.parent)``.
    Separated from :func:`observe_verified_release` so activation can hold a
    single serialized lock across observation, pre-activation recheck, and
    host mutation without recursive locking.
    """
    su = _load_self_update()
    _ensure_secure_dir(trust_path.parent, env=env)
    host = verified_release.host_entry.host
    channel = verified_release.channel
    key = _scope_key(host, channel)

    raw = _read_hardened_file(trust_path, env=env)
    entries: Dict[str, Dict[str, Any]] = {} if raw is None else _parse_store(raw)
    existing = _entry_to_record(key, entries[key]) if key in entries else None

    new_gen = verified_release.bootstrap_generation
    new_epoch = verified_release.key_epoch
    new_seq = verified_release.release_sequence
    new_digest = verified_release.manifest_sha256
    new_ver = verified_release.host_entry.version

    merged_td: Dict[int, str] = dict(existing.transition_digests) if existing else {}
    pending_conflict: Optional[Dict[str, Any]] = existing.conflict if existing is not None else None
    if existing is not None:
        if new_gen < existing.bootstrap_generation:
            raise TrustRollbackError(
                f"Refusing bootstrap_generation downgrade ({new_gen} < {existing.bootstrap_generation})"
            )
        if new_gen == existing.bootstrap_generation:
            if pending_conflict is not None:
                ckind = pending_conflict.get("kind")
                cseq = pending_conflict.get("sequence")
                if ckind == "key_fork":
                    raise TrustConflictError(
                        f"Unresolved authenticated key fork blocks updates: {pending_conflict.get('reason')}"
                    )
                if ckind == "manifest_collision" and isinstance(cseq, int):
                    if new_seq <= cseq:
                        raise TrustConflictError(
                            f"Unresolved manifest collision at sequence {cseq}: {pending_conflict.get('reason')}"
                        )
                    # Strictly higher unambiguous continuation clears manifest collision.
                    pending_conflict = None
            if new_epoch < existing.current_key_epoch:
                raise TrustRollbackError(
                    f"Refusing retired key_epoch ({new_epoch} < {existing.current_key_epoch})"
                )
        else:
            # Higher bootstrap_generation supersedes old transition chain and conflicts
            # while preserving highest_release_sequence monotonicity.
            merged_td = {}
            pending_conflict = None

        if new_seq < existing.highest_release_sequence:
            raise TrustRollbackError(
                f"Refusing release rollback (sequence {new_seq} < {existing.highest_release_sequence})"
            )
        if new_seq == existing.highest_release_sequence and new_digest != existing.manifest_sha256:
            raise TrustConflictError(
                f"Conflicting manifest digest for release sequence {new_seq}"
            )

    if transition_digests is None:
        raw_td = getattr(verified_release, "transition_digests", ())
        transition_digests = dict(raw_td) if raw_td else None
    if transition_digests:
        for ep, dig in transition_digests.items():
            prev = merged_td.get(ep)
            if prev is not None and prev != dig:
                raise TrustConflictError(f"Forked key transition record for epoch {ep}")
            merged_td[ep] = dig

    cand_floor = max(int(getattr(verified_release.active_keys, "min_release_sequence", 1) or 1), 1)
    if existing is not None and new_gen == existing.bootstrap_generation and existing.last_transition_floor is not None:
        new_transition_floor: Optional[int] = max(existing.last_transition_floor, cand_floor)
    else:
        new_transition_floor = cand_floor if (transition_digests or cand_floor > 1) else (
            existing.last_transition_floor if (existing is not None and new_gen == existing.bootstrap_generation) else None
        )

    is_retry = (
        existing is not None
        and existing.bootstrap_generation == new_gen
        and existing.highest_release_sequence == new_seq
        and existing.manifest_sha256 == new_digest
    )
    advanced = (
        existing is None
        or new_gen > existing.bootstrap_generation
        or new_epoch > existing.current_key_epoch
        or new_seq > existing.highest_release_sequence
        or tuple(sorted(merged_td.items())) != existing.transition_digests
        or new_transition_floor != existing.last_transition_floor
        or pending_conflict != existing.conflict
    )

    rec = TrustRecord(
        host=host,
        channel=channel,
        bootstrap_generation=new_gen,
        current_key_epoch=new_epoch,
        highest_release_sequence=new_seq,
        manifest_sha256=new_digest,
        last_observed_host_version=new_ver,
        active_ed25519_public_key_b64=base64.b64encode(
            verified_release.active_keys.ed25519_public_key
        ).decode("ascii"),
        active_ml_dsa_65_public_key_b64=base64.b64encode(
            verified_release.active_keys.ml_dsa_65_public_key
        ).decode("ascii"),
        transition_digests=tuple(sorted(merged_td.items())),
        last_transition_floor=new_transition_floor,
        conflict=pending_conflict,
    )
    if advanced or existing is None:
        entries[key] = _record_to_entry(rec)
        payload = (
            json.dumps({"format": TRUST_STATE_FORMAT, "entries": entries}, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _write_hardened_atomic(trust_path, payload, env=env)

    should_install = False
    if installed_version is not None:
        inst_v = su.parse_version(installed_version)
        cand_v = su.parse_version(new_ver)
        should_install = bool(inst_v and cand_v and cand_v > inst_v)

    return ObservationOutcome(
        record=rec,
        advanced=advanced,
        is_retry=is_retry,
        should_install=should_install,
    )


def observe_verified_release(
    trust_path: Path,
    verified_release: Any,
    *,
    installed_version: Optional[str] = None,
    transition_digests: Optional[Mapping[int, str]] = None,
    lock_timeout: float = 1.5,
    nonblocking: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> ObservationOutcome:
    """Validate rollback/conflict invariants under lock and persist trust state.

    Accepts a ``release_manifest.VerifiedRelease``. Raises TrustRollbackError
    on older sequence/generation/epoch, TrustConflictError on a different
    manifest digest for the same sequence, ``self_update.UpdateLockBusyError``
    when the lock is contended past ``lock_timeout``, and TrustStateError on
    corrupt, unreadable, or unwritable state.
    """
    su = _load_self_update()
    _ensure_secure_dir(trust_path.parent, env=env)
    with su._start_lock(trust_path.parent, timeout=lock_timeout, nonblocking=nonblocking):
        return observe_verified_release_locked(
            trust_path,
            verified_release,
            installed_version=installed_version,
            transition_digests=transition_digests,
            env=env,
        )
