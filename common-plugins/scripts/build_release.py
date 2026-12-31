#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Build deterministic token-usage .zip archives from Git and dual-sign them.

Maintainer-only release tooling. Exports each plugin tree directly from a
committed Git tree (``git ls-tree`` + ``git cat-file``), never from the
working tree, so dirty edits, local mode drift, and untracked scratch files
can never enter a release archive.

Produces:
* Three deterministic ``.zip`` archives (one per host: agy, claude, codex)
  with ``create_system = 3`` (Unix), normalized ``0644`` / ``0755`` modes,
  fixed ZIP timestamp (1980-01-01 00:00:00), sorted entries, and NFC
  case-folded collision checks.
* One ``token-usage-release.json`` envelope dual-signed locally with Ed25519
  and ML-DSA-65 via external OpenSSL >= 3.5.

Before moving staged outputs into ``--output-dir``, every generated signature
and archive digest is round-trip verified with the bundled pure-Python
verifiers (``release_manifest.py`` + ``signature_verify.py``).  Private keys
and build output must live outside the Git checkout.
"""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

HOST_LAYOUT: Dict[str, Dict[str, str]] = {
    "agy": {
        "prefix": "agy-plugins/token-usage",
        "manifest": "plugin.json",
        "archive_prefix": "agy-token-usage",
    },
    "claude": {
        "prefix": "claude-plugins/token-usage",
        "manifest": ".claude-plugin/plugin.json",
        "archive_prefix": "claude-token-usage",
    },
    "codex": {
        "prefix": "codex-plugins/token-usage",
        "manifest": ".codex-plugin/plugin.json",
        "archive_prefix": "codex-token-usage",
    },
}

FIXED_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)
LEDGER_FORMAT = "token-usage-release-ledger-v1"
_OPENSSL_VERSION_RE = re.compile(r"^OpenSSL\s+(\d+)\.(\d+)\.(\d+)")
_PLUGIN_VERSION_RE = re.compile(r"""^PLUGIN_VERSION\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_APP_VERSION_RE = re.compile(r"""\bAPP_VERSION\s*=\s*["']([^"']+)["']""")


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire a blocking exclusive lock across POSIX (flock) and Windows (msvcrt)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_ledger(ledger_path: Path) -> Dict[str, Any]:
    if not ledger_path.exists():
        return {"format": LEDGER_FORMAT, "entries": {}}
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseBuildError(f"Unreadable release sequence ledger ({ledger_path}): {exc}") from None
    if not isinstance(data, dict) or data.get("format") != LEDGER_FORMAT or not isinstance(data.get("entries"), dict):
        raise ReleaseBuildError(f"Invalid release sequence ledger format: {ledger_path}")
    return data


def _extract_packaged_trusted_keys(repo: Path, commit: str, rm: Any) -> Any:
    """Read PRODUCTION_* starting pins from the packaged commit's release_manifest.py via AST."""
    rel_path = "agy-plugins/token-usage/scripts/release_manifest.py"
    try:
        source = _git(repo, "show", f"{commit}:{rel_path}")
    except ReleaseBuildError as exc:
        raise ReleaseBuildError(
            f"Cannot load starting trust pins from {commit}:{rel_path}: {exc}"
        ) from None
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        raise ReleaseBuildError(f"Cannot parse {commit}:{rel_path}: {exc}") from None
    wanted = {
        "PRODUCTION_BOOTSTRAP_GENERATION",
        "PRODUCTION_KEY_EPOCH",
        "PRODUCTION_MIN_RELEASE_SEQUENCE",
        "PRODUCTION_ED25519_PUBLIC_KEY_B64",
        "PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64",
    }
    found: Dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in wanted:
                try:
                    found[name] = ast.literal_eval(node.value)
                except ValueError as exc:
                    raise ReleaseBuildError(f"Non-literal {name} in {commit}:{rel_path}: {exc}") from None
    missing = wanted - set(found.keys())
    if missing:
        raise ReleaseBuildError(
            f"Packaged {commit}:{rel_path} is missing starting pin constants: {sorted(missing)}"
        )
    ed_pub = rm.b64decode_strict(
        found["PRODUCTION_ED25519_PUBLIC_KEY_B64"],
        "packaged Ed25519 public key",
        expected_len=rm.ED25519_PUBLIC_KEY_BYTES,
    )
    ml_pub = rm.b64decode_strict(
        found["PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64"],
        "packaged ML-DSA-65 public key",
        expected_len=rm.ML_DSA_65_PUBLIC_KEY_BYTES,
    )
    return rm.TrustedKeys(
        bootstrap_generation=found["PRODUCTION_BOOTSTRAP_GENERATION"],
        key_epoch=found["PRODUCTION_KEY_EPOCH"],
        ed25519_public_key=ed_pub,
        ml_dsa_65_public_key=ml_pub,
        min_release_sequence=found["PRODUCTION_MIN_RELEASE_SEQUENCE"],
    )


_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
_ML_DSA_65_SPKI_PREFIX = bytes.fromhex("308207b2300b0609608648016503040312038207a100")
_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
_MAX_EXTRACTED_FILES = 1000


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if resolved paths are equal or either contains the other."""
    ra = a.resolve()
    rb = b.resolve()
    return ra == rb or rb in ra.parents or ra in rb.parents


def _parse_version_tuple(raw: str) -> Optional[Tuple[int, ...]]:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", raw.strip())
    if not m:
        return None
    return tuple(int(p) for p in m.group(1).split("."))


def _dir_matches_exact_files(target: Path, expected_files: Mapping[str, bytes]) -> bool:
    """Return True iff target is a real directory holding exactly expected_files."""
    if os.path.islink(target) or not target.is_dir():
        return False
    found: Dict[str, Path] = {}
    try:
        for entry in os.scandir(target):
            if os.path.islink(entry.path) or not entry.is_file(follow_symlinks=False):
                return False
            found[entry.name] = Path(entry.path)
    except OSError:
        return False
    if set(found.keys()) != set(expected_files.keys()):
        return False
    for name, expected in expected_files.items():
        try:
            actual = found[name].read_bytes()
        except OSError:
            return False
        if hashlib.sha256(actual).digest() != hashlib.sha256(expected).digest():
            return False
    return True


def _publish_dir_nondestructive(publish_stage: Path, target_dir: Path, expected_files: Mapping[str, bytes], label: str) -> bool:
    """Atomically publish publish_stage to an unused target_dir without deleting existing files.

    Returns True if target_dir already held the exact matching artifact set
    (unchanged), False if publish_stage was moved into place.
    """
    if os.path.islink(target_dir):
        raise ReleaseBuildError(f"Refusing symlink {label} destination: {target_dir}")
    if os.path.lexists(target_dir):
        if _dir_matches_exact_files(target_dir, expected_files):
            return True
        raise ReleaseBuildError(
            f"Refusing to overwrite or delete pre-existing non-matching {label}: {target_dir}. "
            "Use a fresh per-release directory."
        )
    os.rename(publish_stage, target_dir)
    return False


def _preflight_extract_archive(archive_bytes: bytes, verifier_repo: Path, label: str) -> None:
    """Validate archive extraction limits via self_update.safe_extract_zip()."""
    scripts_dir = verifier_repo / "agy-plugins" / "token-usage" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import self_update  # noqa: E402

    with tempfile.TemporaryDirectory(prefix="token-usage-zipcheck-") as td:
        try:
            self_update.safe_extract_zip(
                archive_bytes,
                Path(td) / "extract",
                max_bytes=_MAX_EXTRACTED_BYTES,
                max_files=_MAX_EXTRACTED_FILES,
            )
        except Exception as exc:
            raise ReleaseBuildError(f"Archive preflight extraction failed for {label}: {exc}") from None


def _atomic_replace_dir(publish_stage: Path, output_dir: Path) -> None:
    """Legacy wrapper retained only for unused/empty destinations."""
    if os.path.lexists(output_dir):
        raise ReleaseBuildError(
            f"Refusing to delete pre-existing directory: {output_dir}"
        )
    os.rename(publish_stage, output_dir)


class ReleaseBuildError(RuntimeError):
    """Raised when release archive generation or signing fails."""


def _git(repo: Path, *args: str, binary: bool = False) -> Any:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseBuildError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout if binary else proc.stdout.decode("utf-8")


def _path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def ensure_outside_checkout(repo: Path, path: Path, label: str) -> None:
    top = Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve()
    if _path_within(path, top):
        raise ReleaseBuildError(f"{label} ({path}) must be outside the Git checkout ({top})")


def resolve_openssl(env: Optional[Mapping[str, str]] = None) -> str:
    """Locate an OpenSSL >= 3.5 binary (rejecting LibreSSL and older OpenSSL)."""
    environ = os.environ if env is None else env
    candidates: List[str] = []
    explicit = (environ.get("OPENSSL_BIN") or "").strip()
    if explicit:
        candidates.append(explicit)
    else:
        for p in (
            "/opt/homebrew/opt/openssl@3/bin/openssl",
            "/usr/local/opt/openssl@3/bin/openssl",
            "/opt/local/bin/openssl",
        ):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                candidates.append(p)
        found = shutil.which("openssl", path=environ.get("PATH"))
        if found and found not in candidates:
            candidates.append(found)

    errors: List[str] = []
    for cand in candidates:
        try:
            proc = subprocess.run([cand, "version"], capture_output=True, text=True, timeout=10, check=False)
        except OSError as exc:
            errors.append(f"{cand}: {exc}")
            continue
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            errors.append(f"{cand}: exit {proc.returncode}: {out}")
            continue
        m = _OPENSSL_VERSION_RE.match(out)
        if not m:
            errors.append(f"{cand}: unsupported version string {out!r} (need OpenSSL >= 3.5)")
            continue
        major, minor = int(m.group(1)), int(m.group(2))
        if (major, minor) < (3, 5):
            errors.append(f"{cand}: {out!r} is older than OpenSSL 3.5")
            continue
        return cand

    detail = "; ".join(errors) if errors else "no openssl binary found"
    raise ReleaseBuildError(
        f"OpenSSL >= 3.5 is required for ML-DSA-65 signing ({detail}). "
        "Install OpenSSL 3.5+ (e.g. Homebrew openssl@3) or set OPENSSL_BIN."
    )


def _list_git_tree(repo: Path, commit: str, prefix: str) -> Tuple[str, List[Tuple[str, str, str]]]:
    """Return (tree_sha, sorted [(mode, blob_sha, rel_path)]) for commit:prefix."""
    tree_sha = _git(repo, "rev-parse", f"{commit}:{prefix}").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise ReleaseBuildError(f"Invalid tree SHA for {commit}:{prefix}: {tree_sha!r}")
    raw = _git(repo, "ls-tree", "-r", "-z", tree_sha, binary=True)
    entries: List[Tuple[str, str, str]] = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        meta, path_bytes = item.split(b"\t", 1)
        parts = meta.decode("ascii").split()
        if len(parts) != 3:
            raise ReleaseBuildError(f"Unexpected ls-tree entry: {meta!r}")
        mode, obj_type, blob_sha = parts
        rel_path = path_bytes.decode("utf-8")
        if obj_type != "blob":
            raise ReleaseBuildError(f"Unsupported Git object type {obj_type!r} at {prefix}/{rel_path}")
        if mode == "120000":
            raise ReleaseBuildError(f"Refusing symlink in release tree: {prefix}/{rel_path}")
        if mode not in ("100644", "100755"):
            raise ReleaseBuildError(f"Unsupported Git file mode {mode!r} at {prefix}/{rel_path}")
        entries.append((mode, blob_sha, rel_path))
    entries.sort(key=lambda e: e[2])
    return tree_sha, entries


def _check_nfc_case_collisions(paths: Sequence[str], prefix: str) -> None:
    seen: Dict[str, str] = {}
    for rel in paths:
        norm = unicodedata.normalize("NFC", rel).casefold()
        prev = seen.get(norm)
        if prev is not None:
            raise ReleaseBuildError(
                f"NFC case-colliding paths in {prefix}: {prev!r} vs {rel!r}"
            )
        seen[norm] = rel


def _extract_version_and_verify_agreement(
    host: str,
    files: Mapping[str, bytes],
) -> str:
    manifest_path = HOST_LAYOUT[host]["manifest"]
    if manifest_path not in files:
        raise ReleaseBuildError(f"{host}: missing manifest {manifest_path}")
    try:
        manifest = json.loads(files[manifest_path].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReleaseBuildError(f"{host}: invalid {manifest_path}: {exc}") from None
    if manifest.get("name") != "token-usage":
        raise ReleaseBuildError(f"{host}: manifest name is {manifest.get('name')!r}, expected 'token-usage'")
    version = manifest.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ReleaseBuildError(f"{host}: manifest is missing version")
    version = version.strip()

    prefs = files.get("scripts/preferences.py")
    if prefs is not None:
        m = _PLUGIN_VERSION_RE.search(prefs.decode("utf-8"))
        if not m or m.group(1) != version:
            found = m.group(1) if m else None
            raise ReleaseBuildError(
                f"{host}: version disagreement between {manifest_path} ({version!r}) "
                f"and scripts/preferences.py PLUGIN_VERSION ({found!r})"
            )

    app_html = files.get("ui/app.html")
    if app_html is not None:
        m = _APP_VERSION_RE.search(app_html.decode("utf-8"))
        if not m or m.group(1) != version:
            found = m.group(1) if m else None
            raise ReleaseBuildError(
                f"{host}: version disagreement between {manifest_path} ({version!r}) "
                f"and ui/app.html APP_VERSION ({found!r})"
            )
    return version


def build_deterministic_zip(
    *,
    repo: Path,
    commit: str,
    host: str,
    dest_dir: Path,
) -> Dict[str, Any]:
    """Export one host plugin tree from Git into a deterministic .zip archive."""
    cfg = HOST_LAYOUT[host]
    prefix = cfg["prefix"]
    tree_sha, entries = _list_git_tree(repo, commit, prefix)
    _check_nfc_case_collisions([e[2] for e in entries], prefix)

    files: Dict[str, bytes] = {}
    for _mode, blob_sha, rel_path in entries:
        files[rel_path] = _git(repo, "cat-file", "blob", blob_sha, binary=True)

    version = _extract_version_and_verify_agreement(host, files)
    top_dir = f"{cfg['archive_prefix']}-{version}"
    archive_filename = f"{top_dir}.zip"
    archive_path = dest_dir / archive_filename

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        # Emit explicit sorted directory entries and file entries with Unix
        # create_system=3, normalized 0644/0755 permissions, fixed timestamp,
        # and empty extra (UID/GID 0).
        dirs = set()
        for _mode, _blob_sha, rel_path in entries:
            parts = rel_path.split("/")
            for i in range(len(parts) - 1):
                dirs.add("/".join(parts[: i + 1]))

        def _dir_info(arcname: str) -> zipfile.ZipInfo:
            zi = zipfile.ZipInfo(filename=arcname, date_time=FIXED_ZIP_DATE_TIME)
            zi.create_system = 3
            zi.compress_type = zipfile.ZIP_STORED
            zi.external_attr = (0o040755 << 16) | 0x10
            zi.extra = b""
            return zi

        zf.writestr(_dir_info(f"{top_dir}/"), b"")
        for d in sorted(dirs):
            zf.writestr(_dir_info(f"{top_dir}/{d}/"), b"")

        for mode, _blob_sha, rel_path in entries:
            posix_mode = 0o100755 if mode == "100755" else 0o100644
            zi = zipfile.ZipInfo(filename=f"{top_dir}/{rel_path}", date_time=FIXED_ZIP_DATE_TIME)
            zi.create_system = 3
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = posix_mode << 16
            zi.extra = b""
            zf.writestr(zi, files[rel_path])

    archive_bytes = archive_path.read_bytes()
    return {
        "tree_sha": tree_sha,
        "version": version,
        "archive_filename": archive_filename,
        "archive_size": len(archive_bytes),
        "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
    }


def _extract_raw_public_key(openssl_bin: str, priv_key: Path, expected_len: int) -> bytes:
    proc = subprocess.run(
        [openssl_bin, "pkey", "-in", str(priv_key), "-pubout", "-outform", "DER"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseBuildError(f"Failed to derive public key from {priv_key}: {err}")
    der = proc.stdout
    if expected_len == 32:
        expected_prefix = _ED25519_SPKI_PREFIX
        alg = "Ed25519"
    elif expected_len == 1952:
        expected_prefix = _ML_DSA_65_SPKI_PREFIX
        alg = "ML-DSA-65"
    else:
        raise ReleaseBuildError(f"Unsupported public key length {expected_len}")
    if len(der) != len(expected_prefix) + expected_len or not der.startswith(expected_prefix):
        raise ReleaseBuildError(
            f"Unexpected {alg} SPKI DER encoding/length ({len(der)} bytes) for {priv_key}"
        )
    return der[len(expected_prefix):]


def _openssl_sign(openssl_bin: str, priv_key: Path, data: bytes, work_dir: Path, label: str) -> bytes:
    msg_file = work_dir / f"{label}.msg"
    sig_file = work_dir / f"{label}.sig"
    msg_file.write_bytes(data)
    proc = subprocess.run(
        [
            openssl_bin,
            "pkeyutl",
            "-sign",
            "-inkey",
            str(priv_key),
            "-rawin",
            "-in",
            str(msg_file),
            "-out",
            str(sig_file),
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseBuildError(f"OpenSSL signing failed for {label}: {err}")
    return sig_file.read_bytes()


def _load_release_manifest_module(repo: Path) -> Any:
    scripts_dir = repo / "agy-plugins" / "token-usage" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import release_manifest  # noqa: E402

    return release_manifest


def create_key_transition(
    *,
    repo: Path,
    bootstrap_generation: int,
    from_key_epoch: int,
    to_key_epoch: int,
    not_before_release_seq: int,
    old_ed25519_key: Path,
    old_ml_dsa_65_key: Path,
    new_ed25519_key: Path,
    new_ml_dsa_65_key: Path,
    transitions_file: Optional[Path] = None,
    openssl_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    verifier_repo: Optional[Path] = None,
    root_keys: Optional[Any] = None,
) -> Dict[str, Any]:
    """Create and dual-sign a planned epoch key-transition record.

    Requires both old private keys and both new private keys (all outside the
    Git checkout). If an old private key is lost, do not fabricate a transition;
    publish a higher ``bootstrap_generation`` via ``thunk.org`` manual recovery.

    When appending to an existing ``transitions_file``, verifies the full
    cumulative chain starting from epoch 1 (continuity, generation, activation
    floors, and envelope capacity) before writing atomically.
    """
    repo = Path(repo).resolve()
    for label, kp in (
        ("old Ed25519 key", old_ed25519_key),
        ("old ML-DSA-65 key", old_ml_dsa_65_key),
        ("new Ed25519 key", new_ed25519_key),
        ("new ML-DSA-65 key", new_ml_dsa_65_key),
    ):
        ensure_outside_checkout(repo, Path(kp).resolve(), label)
        if not Path(kp).is_file():
            raise ReleaseBuildError(
                f"Missing {label}: {kp}. Planned rotation requires all old and new private keys; "
                "if an old key is unrecoverable, publish a higher bootstrap_generation via thunk.org recovery."
            )
    if to_key_epoch != from_key_epoch + 1 or from_key_epoch < 1:
        raise ReleaseBuildError(f"Invalid key epoch transition {from_key_epoch} -> {to_key_epoch}")
    if isinstance(not_before_release_seq, bool) or not isinstance(not_before_release_seq, int) or not_before_release_seq < 1:
        raise ReleaseBuildError("not_before_release_seq must be a positive integer")

    openssl = openssl_bin or resolve_openssl(env=env)
    rm = _load_release_manifest_module(verifier_repo or Path(__file__).resolve().parents[2])

    old_ed_pub = _extract_raw_public_key(openssl, Path(old_ed25519_key), rm.ED25519_PUBLIC_KEY_BYTES)
    old_ml_pub = _extract_raw_public_key(openssl, Path(old_ml_dsa_65_key), rm.ML_DSA_65_PUBLIC_KEY_BYTES)
    new_ed_pub = _extract_raw_public_key(openssl, Path(new_ed25519_key), rm.ED25519_PUBLIC_KEY_BYTES)
    new_ml_pub = _extract_raw_public_key(openssl, Path(new_ml_dsa_65_key), rm.ML_DSA_65_PUBLIC_KEY_BYTES)

    record = {
        "format": rm.TRANSITION_FORMAT,
        "product": rm.PRODUCT_NAME,
        "bootstrap_generation": bootstrap_generation,
        "from_key_epoch": from_key_epoch,
        "to_key_epoch": to_key_epoch,
        "not_before_release_seq": not_before_release_seq,
        "new_keys": {
            "ed25519_public_key_b64": base64.b64encode(new_ed_pub).decode("ascii"),
            "ml_dsa_65_public_key_b64": base64.b64encode(new_ml_pub).decode("ascii"),
        },
    }
    record_bytes = (json.dumps(record, indent=2) + "\n").encode("utf-8")
    signing_input = rm.TRANSITION_DOMAIN_PREAMBLE + record_bytes

    with tempfile.TemporaryDirectory(prefix="token-usage-transition-") as td:
        work = Path(td)
        old_ed_sig = _openssl_sign(openssl, Path(old_ed25519_key), signing_input, work, "old_ed")
        old_ml_sig = _openssl_sign(openssl, Path(old_ml_dsa_65_key), signing_input, work, "old_ml")
        new_ed_sig = _openssl_sign(openssl, Path(new_ed25519_key), signing_input, work, "new_ed")
        new_ml_sig = _openssl_sign(openssl, Path(new_ml_dsa_65_key), signing_input, work, "new_ml")

    item = {
        "record_b64": base64.b64encode(record_bytes).decode("ascii"),
        "old_signatures": {
            "ed25519": base64.b64encode(old_ed_sig).decode("ascii"),
            "ml-dsa-65": base64.b64encode(old_ml_sig).decode("ascii"),
        },
        "new_signatures": {
            "ed25519": base64.b64encode(new_ed_sig).decode("ascii"),
            "ml-dsa-65": base64.b64encode(new_ml_sig).decode("ascii"),
        },
    }

    old_trusted = rm.TrustedKeys(bootstrap_generation, from_key_epoch, old_ed_pub, old_ml_pub)
    active, _min_seq, _digests = rm.verify_key_transitions([item], root_keys=old_trusted)
    if active.key_epoch != to_key_epoch or active.ed25519_public_key != new_ed_pub or active.ml_dsa_65_public_key != new_ml_pub:
        raise ReleaseBuildError("Round-trip key transition verification produced unexpected active keys")

    if transitions_file is not None:
        tpath = Path(transitions_file).resolve()
        ensure_outside_checkout(repo, tpath, "transitions file")
        existing: List[Dict[str, Any]] = []
        if tpath.is_file():
            existing = json.loads(tpath.read_text(encoding="utf-8"))
            if not isinstance(existing, list):
                raise ReleaseBuildError(f"Transitions file {tpath} must contain a JSON array")
        combined = [*existing, item]
        if root_keys is None and existing:
            root_keys = _extract_packaged_trusted_keys(repo, "HEAD", rm)
        if root_keys is not None:
            full_active, _full_floor, _full_digs = rm.verify_key_transitions(
                combined, root_keys=root_keys, expected_product=rm.PRODUCT_NAME
            )
            if full_active.key_epoch != to_key_epoch:
                raise ReleaseBuildError("Cumulative transition chain did not reach target key_epoch")
        serialized = (json.dumps(combined, indent=2) + "\n").encode("utf-8")
        # Leave headroom for manifest_b64 + signatures inside MAX_ENVELOPE_BYTES (512 KiB).
        if len(serialized) > rm.MAX_ENVELOPE_BYTES - 16 * 1024:
            raise ReleaseBuildError(
                f"Cumulative key transitions ({len(serialized)} bytes) approach the 512 KiB envelope limit"
            )
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = tpath.with_name(f".{tpath.name}.{os.getpid()}.tmp")
        tmp.write_bytes(serialized)
        os.replace(tmp, tpath)

    return item


def build_and_sign_release(
    *,
    repo: Path,
    commit: str,
    release_sequence: int,
    output_dir: Path,
    ed25519_key: Path,
    ml_dsa_65_key: Path,
    bootstrap_generation: int = 1,
    key_epoch: int = 1,
    channel: str = "stable",
    key_transitions: Optional[List[Dict[str, Any]]] = None,
    openssl_bin: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    verifier_repo: Optional[Path] = None,
    trusted_keys: Optional[Any] = None,
    sequence_ledger: Optional[Path] = None,
    transitions_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build all three deterministic .zip archives from one Git commit and dual-sign."""
    repo = Path(repo).resolve()
    raw_output_dir = Path(output_dir)
    if os.path.islink(raw_output_dir):
        raise ReleaseBuildError(f"Refusing symlink output directory: {raw_output_dir}")
    output_dir = raw_output_dir.resolve()
    ed25519_key = Path(ed25519_key).resolve()
    ml_dsa_65_key = Path(ml_dsa_65_key).resolve()
    if sequence_ledger is None:
        raise ReleaseBuildError(
            "An explicit stable --sequence-ledger path is required to enforce cross-generation monotonicity."
        )
    ledger_path = Path(sequence_ledger).resolve()
    snapshot_root = ledger_path.with_suffix(".artifacts")
    tfile_path = Path(transitions_file).resolve() if transitions_file is not None else None

    ensure_outside_checkout(repo, output_dir, "output directory")
    ensure_outside_checkout(repo, ed25519_key, "Ed25519 private key")
    ensure_outside_checkout(repo, ml_dsa_65_key, "ML-DSA-65 private key")
    ensure_outside_checkout(repo, ledger_path, "sequence ledger")
    if tfile_path is not None:
        ensure_outside_checkout(repo, tfile_path, "transitions file")

    protected_inputs: List[Tuple[str, Path]] = [
        ("Ed25519 private key", ed25519_key),
        ("ML-DSA-65 private key", ml_dsa_65_key),
        ("sequence ledger", ledger_path),
        ("snapshot directory", snapshot_root),
    ]
    if tfile_path is not None:
        protected_inputs.append(("transitions file", tfile_path))
    for label, ppath in protected_inputs:
        if _paths_overlap(output_dir, ppath):
            raise ReleaseBuildError(
                f"output directory ({output_dir}) must not overlap {label} ({ppath})"
            )

    if not ed25519_key.is_file():
        raise ReleaseBuildError(f"Missing Ed25519 private key: {ed25519_key}")
    if not ml_dsa_65_key.is_file():
        raise ReleaseBuildError(f"Missing ML-DSA-65 private key: {ml_dsa_65_key}")
    if isinstance(release_sequence, bool) or not isinstance(release_sequence, int) or release_sequence < 1:
        raise ReleaseBuildError("release_sequence must be a positive integer")

    source_commit = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    openssl = openssl_bin or resolve_openssl(env=env)
    rm = _load_release_manifest_module(verifier_repo or Path(__file__).resolve().parents[2])
    starting_keys = (
        trusted_keys if trusted_keys is not None else _extract_packaged_trusted_keys(repo, source_commit, rm)
    )
    if bootstrap_generation != starting_keys.bootstrap_generation:
        raise ReleaseBuildError(
            f"bootstrap_generation {bootstrap_generation} != starting pin {starting_keys.bootstrap_generation}"
        )
    if release_sequence < starting_keys.min_release_sequence:
        raise ReleaseBuildError(
            f"release_sequence {release_sequence} < starting pin minimum {starting_keys.min_release_sequence}"
        )

    transitions = list(key_transitions or [])
    if transitions:
        chain_active, chain_floor, _chain_digests = rm.verify_key_transitions(
            transitions,
            root_keys=starting_keys,
            expected_product=rm.PRODUCT_NAME,
        )
        if chain_active.key_epoch != key_epoch:
            raise ReleaseBuildError(
                f"Cumulative transition chain reaches epoch {chain_active.key_epoch}, "
                f"expected key_epoch {key_epoch}"
            )
        if release_sequence < max(starting_keys.min_release_sequence, chain_floor):
            raise ReleaseBuildError(
                f"release_sequence {release_sequence} < transition floor {max(starting_keys.min_release_sequence, chain_floor)}"
            )
    elif key_epoch != starting_keys.key_epoch:
        raise ReleaseBuildError(
            f"key_epoch {key_epoch} != starting pin epoch {starting_keys.key_epoch} with empty key_transitions"
        )
    record_bytes_list: List[bytes] = []
    for item in transitions:
        if not isinstance(item, dict) or "record_b64" not in item:
            raise ReleaseBuildError("key_transitions entry must be an object with record_b64")
        record_bytes_list.append(rm.b64decode_strict(item["record_b64"], "key_transitions[].record_b64"))
    transitions_sha256 = rm.compute_transitions_sha256(record_bytes_list)

    ledger_key = f"{channel}:{bootstrap_generation}:{release_sequence}"
    lock_path = ledger_path.with_suffix(ledger_path.suffix + ".lock")
    snapshot_root = ledger_path.with_suffix(".artifacts")
    entry_snapshot = snapshot_root / ledger_key.replace(":", "_")

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        existing = ledger["entries"].get(ledger_key)

        with tempfile.TemporaryDirectory(prefix="token-usage-release-build-", dir=str(output_dir.parent)) as td:
            work = Path(td)
            publish_stage = work / "publish"
            publish_stage.mkdir()
            hosts_meta: Dict[str, Dict[str, Any]] = {}
            for host in ("agy", "claude", "codex"):
                hosts_meta[host] = build_deterministic_zip(
                    repo=repo,
                    commit=source_commit,
                    host=host,
                    dest_dir=publish_stage,
                )

            # Option 1: all three variants must share a single unified version.
            versions = {h: hosts_meta[h]["version"] for h in ("agy", "claude", "codex")}
            if len(set(versions.values())) != 1:
                raise ReleaseBuildError(
                    f"All three plugin variants must share the same version, got {versions}"
                )
            unified_version = versions["agy"]
            parsed_ver = _parse_version_tuple(unified_version)
            if parsed_ver is None:
                raise ReleaseBuildError(f"Unsupported unified release version format: {unified_version!r}")

            # Preflight archive extraction limits on all three ZIPs before signing or committing ledger.
            v_repo = verifier_repo or Path(__file__).resolve().parents[2]
            for host in ("agy", "claude", "codex"):
                fname = hosts_meta[host]["archive_filename"]
                _preflight_extract_archive((publish_stage / fname).read_bytes(), v_repo, fname)

            # Option B: bind the ordered key_transitions chain inside signed release.json.
            manifest = {
                "format": rm.MANIFEST_FORMAT,
                "product": rm.PRODUCT_NAME,
                "channel": channel,
                "bootstrap_generation": bootstrap_generation,
                "key_epoch": key_epoch,
                "release_sequence": release_sequence,
                "source_commit": source_commit,
                "transitions_sha256": transitions_sha256,
                "hosts": hosts_meta,
            }
            manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
            manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

            if existing is not None:
                if existing.get("manifest_sha256") != manifest_sha256:
                    raise ReleaseBuildError(
                        f"Release sequence {release_sequence} ({channel}, gen {bootstrap_generation}) "
                        f"already recorded with different manifest digest "
                        f"{existing.get('manifest_sha256')} != {manifest_sha256}"
                    )
                # Unchanged retry: reuse exact original signed envelope and archives.
                if not entry_snapshot.is_dir():
                    raise ReleaseBuildError(
                        f"Missing snapshot directory for retry of sequence {release_sequence}: {entry_snapshot}"
                    )
                orig_envelope = (entry_snapshot / "token-usage-release.json").read_bytes()
                if hashlib.sha256(orig_envelope).hexdigest() != existing.get("envelope_sha256"):
                    raise ReleaseBuildError(f"Snapshot envelope digest mismatch for {ledger_key}")
                expected_out: Dict[str, bytes] = {"token-usage-release.json": orig_envelope}
                for host in ("agy", "claude", "codex"):
                    verified = rm.verify_release_envelope(
                        orig_envelope,
                        host=host,
                        trusted_keys=starting_keys,
                        expected_channel=channel,
                    )
                    fname = verified.host_entry.archive_filename
                    zbytes = (entry_snapshot / fname).read_bytes()
                    if len(zbytes) != verified.host_entry.archive_size:
                        raise ReleaseBuildError(f"Snapshot archive size mismatch for {host}")
                    if hashlib.sha256(zbytes).hexdigest() != verified.host_entry.archive_sha256:
                        raise ReleaseBuildError(f"Snapshot archive SHA-256 mismatch for {host}")
                    (publish_stage / fname).write_bytes(zbytes)
                    expected_out[fname] = zbytes
                (publish_stage / "token-usage-release.json").write_bytes(orig_envelope)
                _publish_dir_nondestructive(publish_stage, output_dir, expected_out, "output directory")
                return {
                    "source_commit": source_commit,
                    "release_sequence": release_sequence,
                    "bootstrap_generation": bootstrap_generation,
                    "key_epoch": key_epoch,
                    "channel": channel,
                    "manifest_sha256": manifest_sha256,
                    "transitions_sha256": transitions_sha256,
                    "hosts": hosts_meta,
                    "output_dir": str(output_dir),
                    "reused": True,
                }

            # Enforce strictly increasing release_sequence ACROSS ALL GENERATIONS
            # and strictly increasing unified versions per channel.
            for other_key, other in ledger["entries"].items():
                if not isinstance(other, dict) or other.get("channel") != channel:
                    continue
                other_seq = other.get("release_sequence")
                if isinstance(other_seq, int) and release_sequence <= other_seq:
                    raise ReleaseBuildError(
                        f"release_sequence {release_sequence} for channel {channel!r} must be strictly "
                        f"greater than existing entry {other_key} (sequence {other_seq}) across all generations"
                    )
                other_hosts = other.get("hosts")
                other_ver = None
                if isinstance(other_hosts, dict) and isinstance(other_hosts.get("agy"), dict):
                    other_ver = other_hosts["agy"].get("version")
                if isinstance(other_ver, str):
                    other_parsed = _parse_version_tuple(other_ver)
                    if other_parsed is not None and parsed_ver <= other_parsed:
                        raise ReleaseBuildError(
                            f"Unified version {unified_version!r} for channel {channel!r} must be strictly "
                            f"greater than existing entry {other_key} (version {other_ver!r})"
                        )

            signing_input = rm.RELEASE_DOMAIN_PREAMBLE + manifest_bytes
            if os.path.lexists(output_dir):
                raise ReleaseBuildError(
                    f"Refusing to overwrite or delete pre-existing non-matching output directory: {output_dir}. "
                    "Use a fresh per-release directory."
                )
            sign_work = work / "_sign"
            sign_work.mkdir()
            ed_sig = _openssl_sign(openssl, ed25519_key, signing_input, sign_work, "ed25519")
            ml_sig = _openssl_sign(openssl, ml_dsa_65_key, signing_input, sign_work, "ml-dsa-65")

            envelope = {
                "format": rm.ENVELOPE_FORMAT,
                "manifest_b64": base64.b64encode(manifest_bytes).decode("ascii"),
                "signatures": {
                    "ed25519": base64.b64encode(ed_sig).decode("ascii"),
                    "ml-dsa-65": base64.b64encode(ml_sig).decode("ascii"),
                },
                "key_transitions": transitions,
            }
            envelope_bytes = (json.dumps(envelope, indent=2) + "\n").encode("utf-8")
            if len(envelope_bytes) > rm.MAX_ENVELOPE_BYTES:
                raise ReleaseBuildError(
                    f"Serialized release envelope ({len(envelope_bytes)} bytes) exceeds "
                    f"MAX_ENVELOPE_BYTES ({rm.MAX_ENVELOPE_BYTES})"
                )
            (publish_stage / "token-usage-release.json").write_bytes(envelope_bytes)

            # Round-trip verify all three outputs against the independently approved
            # starting pins (never blindly trusting keys derived from the signer).
            for host in ("agy", "claude", "codex"):
                verified = rm.verify_release_envelope(
                    envelope_bytes,
                    host=host,
                    trusted_keys=starting_keys,
                    expected_channel=channel,
                )
                zp = publish_stage / verified.host_entry.archive_filename
                zbytes = zp.read_bytes()
                if len(zbytes) != verified.host_entry.archive_size:
                    raise ReleaseBuildError(f"Round-trip archive size mismatch for {host}")
                if hashlib.sha256(zbytes).hexdigest() != verified.host_entry.archive_sha256:
                    raise ReleaseBuildError(f"Round-trip archive SHA-256 mismatch for {host}")

            # Record durable snapshot + sequence ledger before finalizing output_dir.
            expected_artifacts: Dict[str, bytes] = {"token-usage-release.json": envelope_bytes}
            for host in ("agy", "claude", "codex"):
                fname = hosts_meta[host]["archive_filename"]
                expected_artifacts[fname] = (publish_stage / fname).read_bytes()

            snapshot_root.mkdir(parents=True, exist_ok=True)
            snap_tmp = Path(tempfile.mkdtemp(prefix=f".snap-{ledger_key.replace(':', '_')}-", dir=str(snapshot_root)))
            try:
                for fname, fbytes in expected_artifacts.items():
                    (snap_tmp / fname).write_bytes(fbytes)
                _publish_dir_nondestructive(snap_tmp, entry_snapshot, expected_artifacts, "snapshot directory")
            except BaseException:
                shutil.rmtree(snap_tmp, ignore_errors=True)
                raise

            ledger["entries"][ledger_key] = {
                "source_commit": source_commit,
                "release_sequence": release_sequence,
                "bootstrap_generation": bootstrap_generation,
                "key_epoch": key_epoch,
                "channel": channel,
                "manifest_sha256": manifest_sha256,
                "transitions_sha256": transitions_sha256,
                "envelope_sha256": hashlib.sha256(envelope_bytes).hexdigest(),
                "hosts": hosts_meta,
            }
            _atomic_write_json(ledger_path, ledger)

            # Finalize safely without deleting unrelated files in a pre-existing output_dir.
            _publish_dir_nondestructive(publish_stage, output_dir, expected_artifacts, "output directory")

    return {
        "source_commit": source_commit,
        "release_sequence": release_sequence,
        "bootstrap_generation": bootstrap_generation,
        "key_epoch": key_epoch,
        "channel": channel,
        "manifest_sha256": manifest_sha256,
        "transitions_sha256": transitions_sha256,
        "hosts": hosts_meta,
        "output_dir": str(output_dir),
        "reused": False,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] == "create-transition":
        tp = argparse.ArgumentParser(prog="build_release.py create-transition", description="Create and dual-sign a key transition record.")
        tp.add_argument("--repo", default=".", help="Path to teds-kernel-skills Git repository")
        tp.add_argument("--bootstrap-generation", type=int, default=1)
        tp.add_argument("--from-key-epoch", type=int, required=True)
        tp.add_argument("--to-key-epoch", type=int, required=True)
        tp.add_argument("--not-before-release-seq", type=int, required=True)
        tp.add_argument("--old-ed25519-key", required=True)
        tp.add_argument("--old-ml-dsa-65-key", required=True)
        tp.add_argument("--new-ed25519-key", required=True)
        tp.add_argument("--new-ml-dsa-65-key", required=True)
        tp.add_argument("--transitions-file", default="", help="Optional cumulative transitions JSON file outside checkout")
        targs = tp.parse_args(raw_args[1:])
        item = create_key_transition(
            repo=Path(targs.repo),
            bootstrap_generation=targs.bootstrap_generation,
            from_key_epoch=targs.from_key_epoch,
            to_key_epoch=targs.to_key_epoch,
            not_before_release_seq=targs.not_before_release_seq,
            old_ed25519_key=Path(targs.old_ed25519_key),
            old_ml_dsa_65_key=Path(targs.old_ml_dsa_65_key),
            new_ed25519_key=Path(targs.new_ed25519_key),
            new_ml_dsa_65_key=Path(targs.new_ml_dsa_65_key),
            transitions_file=Path(targs.transitions_file) if targs.transitions_file else None,
        )
        print(json.dumps(item, indent=2))
        return 0

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", default=".", help="Path to teds-kernel-skills Git repository")
    p.add_argument("--commit", default="HEAD", help="Git commit to package")
    p.add_argument("--release-sequence", type=int, required=True, help="Monotonic release sequence number")
    p.add_argument("--bootstrap-generation", type=int, default=1)
    p.add_argument("--key-epoch", type=int, default=1)
    p.add_argument("--channel", default="stable")
    p.add_argument("--output-dir", required=True, help="Fresh output directory (must be outside the Git checkout)")
    p.add_argument("--sequence-ledger", required=True, help="Durable authoritative sequence ledger JSON path (outside checkout)")
    p.add_argument("--transitions-file", default="", help="Optional JSON array file of cumulative key transitions (outside checkout)")
    p.add_argument("--ed25519-key", required=True, help="Path to Ed25519 private key PEM (outside checkout)")
    p.add_argument("--ml-dsa-65-key", required=True, help="Path to ML-DSA-65 private key PEM (outside checkout)")
    args = p.parse_args(raw_args)
    repo_path = Path(args.repo).resolve()
    transitions = None
    tfile = Path(args.transitions_file) if args.transitions_file else None
    if tfile is not None:
        ensure_outside_checkout(repo_path, tfile.resolve(), "transitions file")
        transitions = json.loads(tfile.read_text(encoding="utf-8"))
        if not isinstance(transitions, list):
            raise ReleaseBuildError(f"Transitions file {tfile} must contain a JSON array")
    summary = build_and_sign_release(
        repo=repo_path,
        commit=args.commit,
        release_sequence=args.release_sequence,
        output_dir=Path(args.output_dir),
        ed25519_key=Path(args.ed25519_key),
        ml_dsa_65_key=Path(args.ml_dsa_65_key),
        bootstrap_generation=args.bootstrap_generation,
        key_epoch=args.key_epoch,
        channel=args.channel,
        key_transitions=transitions,
        sequence_ledger=Path(args.sequence_ledger),
        transitions_file=tfile,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
