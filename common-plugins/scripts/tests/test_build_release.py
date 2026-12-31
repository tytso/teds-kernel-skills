#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Offline unit tests for common-plugins/scripts/build_release.py."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_release  # noqa: E402

REPO_ROOT = SCRIPTS_DIR.parents[1]
PLUGIN_SCRIPTS_DIR = REPO_ROOT / "agy-plugins" / "token-usage" / "scripts"
if str(PLUGIN_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SCRIPTS_DIR))

import release_manifest as rm  # noqa: E402
import signature_verify  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _make_git_fixture(repo: Path, versions: dict[str, str], *, extra_files: dict[str, tuple[str, int]] | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    for host, cfg in build_release.HOST_LAYOUT.items():
        v = versions[host]
        root = repo / cfg["prefix"]
        manifest_path = root / cfg["manifest"]
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps({"name": "token-usage", "version": v}, indent=2) + "\n", encoding="utf-8")
        scripts = root / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "preferences.py").write_text(f'PLUGIN_VERSION = "{v}"\n', encoding="utf-8")
        helper = scripts / "run.sh"
        helper.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        helper.chmod(0o755)
        ui = root / "ui"
        ui.mkdir(parents=True, exist_ok=True)
        (ui / "app.html").write_text(f'<script>const APP_VERSION = "{v}";</script>\n', encoding="utf-8")
    for rel, (content, mode) in (extra_files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        p.chmod(mode)
    _git(repo, "add", ".")
    # Ensure executable bit in the Git index on Windows as well as POSIX.
    for host, cfg in build_release.HOST_LAYOUT.items():
        _git(repo, "update-index", "--chmod=+x", f"{cfg['prefix']}/scripts/run.sh")
    _git(repo, "commit", "-m", "initial fixture")
    return _git(repo, "rev-parse", "HEAD").strip()


def _make_fake_signer(ed_sig: bytes, ml_sig: bytes):
    def fake_sign(openssl_bin, priv_key, data, work_dir, label):
        return ed_sig if label == "ed25519" else ml_sig

    return fake_sign


def _test_fixture_keys(min_release_sequence: int = 1) -> rm.TrustedKeys:
    return rm.TrustedKeys(
        bootstrap_generation=1,
        key_epoch=1,
        ed25519_public_key=b"\x11" * rm.ED25519_PUBLIC_KEY_BYTES,
        ml_dsa_65_public_key=b"\x22" * rm.ML_DSA_65_PUBLIC_KEY_BYTES,
        min_release_sequence=min_release_sequence,
    )


def _write_packaged_pins(repo: Path, keys: rm.TrustedKeys) -> None:
    rel = repo / "agy-plugins" / "token-usage" / "scripts" / "release_manifest.py"
    rel.parent.mkdir(parents=True, exist_ok=True)
    ed_b64 = base64.b64encode(keys.ed25519_public_key).decode("ascii")
    ml_b64 = base64.b64encode(keys.ml_dsa_65_public_key).decode("ascii")
    rel.write_text(
        f"PRODUCTION_BOOTSTRAP_GENERATION = {keys.bootstrap_generation}\n"
        f"PRODUCTION_KEY_EPOCH = {keys.key_epoch}\n"
        f"PRODUCTION_MIN_RELEASE_SEQUENCE = {keys.min_release_sequence}\n"
        f'PRODUCTION_ED25519_PUBLIC_KEY_B64 = "{ed_b64}"\n'
        f'PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64 = "{ml_b64}"\n',
        encoding="utf-8",
    )


class TestBuildReleaseOffline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_deterministic_zip_ignores_dirty_tree_mode_drift_and_scratch_files(self) -> None:
        repo = self.base / "repo"
        versions = {"agy": "1.7.0", "claude": "1.6.0", "codex": "1.3.0"}
        commit = _make_git_fixture(repo, versions)

        out1 = self.base / "out1"
        out2 = self.base / "out2"
        out1.mkdir()
        out2.mkdir()

        meta1 = {h: build_release.build_deterministic_zip(repo=repo, commit=commit, host=h, dest_dir=out1) for h in versions}

        # Mutate working tree: dirty tracked file, 0600 mode drift, untracked scratch file.
        agy_root = repo / "agy-plugins" / "token-usage"
        (agy_root / "scripts" / "preferences.py").write_text('PLUGIN_VERSION = "9.9.9-dirty"\n', encoding="utf-8")
        (agy_root / "scripts" / "run.sh").chmod(0o600)
        (agy_root / "#TIPS.md#").write_text("emacs autosave scratch\n", encoding="utf-8")

        meta2 = {h: build_release.build_deterministic_zip(repo=repo, commit=commit, host=h, dest_dir=out2) for h in versions}

        self.assertEqual(meta1, meta2)
        for h in versions:
            fname = meta1[h]["archive_filename"]
            b1 = (out1 / fname).read_bytes()
            b2 = (out2 / fname).read_bytes()
            self.assertEqual(b1, b2, f"zip for {h} must be byte-identical across builds")
            with zipfile.ZipFile(out1 / fname, "r") as zf:
                names = zf.namelist()
                self.assertFalse(any("#TIPS.md#" in n for n in names))
                self.assertTrue(any(n.endswith(build_release.HOST_LAYOUT[h]["manifest"]) for n in names))
                for info in zf.infolist():
                    self.assertEqual(info.create_system, 3)
                    self.assertEqual(info.date_time, build_release.FIXED_ZIP_DATE_TIME)
                    self.assertEqual(info.extra, b"")
                    if info.filename.endswith("scripts/run.sh"):
                        self.assertEqual((info.external_attr >> 16) & 0o777, 0o755)
                    elif not info.is_dir():
                        self.assertEqual((info.external_attr >> 16) & 0o777, 0o644)

    def test_case_colliding_filenames_rejected(self) -> None:
        repo = self.base / "repo-case"
        versions = {"agy": "1.7.0", "claude": "1.6.0", "codex": "1.3.0"}
        # Test _check_nfc_case_collisions directly (portable even on case-insensitive macOS/Windows FS).
        with self.assertRaises(build_release.ReleaseBuildError):
            build_release._check_nfc_case_collisions(["plugin.json", "PLUGIN.JSON"], "agy-plugins/token-usage")
        with self.assertRaises(build_release.ReleaseBuildError):
            build_release._check_nfc_case_collisions(["caf\u00e9.txt", "cafe\u0301.txt"], "agy-plugins/token-usage")

    def test_version_disagreement_rejected(self) -> None:
        repo = self.base / "repo-ver"
        versions = {"agy": "1.7.0", "claude": "1.6.0", "codex": "1.3.0"}
        _make_git_fixture(repo, versions)
        (repo / "agy-plugins" / "token-usage" / "ui" / "app.html").write_text(
            '<script>const APP_VERSION = "1.6.9";</script>\n', encoding="utf-8"
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "mismatch")
        commit = _git(repo, "rev-parse", "HEAD").strip()
        out = self.base / "out"
        out.mkdir()
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "version disagreement"):
            build_release.build_deterministic_zip(repo=repo, commit=commit, host="agy", dest_dir=out)

    def test_resolve_openssl_rejects_libressl_and_older_versions(self) -> None:
        def fake_run(cmd, **kwargs):
            if cmd[0] == "/fake/libressl":
                return subprocess.CompletedProcess(cmd, 0, "LibreSSL 3.3.6\n", "")
            if cmd[0] == "/fake/old":
                return subprocess.CompletedProcess(cmd, 0, "OpenSSL 3.4.1 11 Feb 2025\n", "")
            if cmd[0] == "/fake/new":
                return subprocess.CompletedProcess(cmd, 0, "OpenSSL 3.5.0 8 Apr 2025\n", "")
            raise FileNotFoundError(cmd[0])

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            with self.assertRaises(build_release.ReleaseBuildError):
                build_release.resolve_openssl(env={"OPENSSL_BIN": "/fake/libressl"})
            with self.assertRaises(build_release.ReleaseBuildError):
                build_release.resolve_openssl(env={"OPENSSL_BIN": "/fake/old"})
            self.assertEqual(build_release.resolve_openssl(env={"OPENSSL_BIN": "/fake/new"}), "/fake/new")

    def test_keys_and_output_inside_checkout_or_missing_keys_rejected(self) -> None:
        repo = self.base / "repo-paths"
        commit = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.6.0", "codex": "1.3.0"})
        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")

        # Output inside checkout rejected
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "outside the Git checkout"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=1,
                output_dir=repo / "dist",
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                sequence_ledger=self.base / "ledger-chk.json",
            )

        # Private key inside checkout rejected
        in_repo_key = repo / "ed.pem"
        in_repo_key.write_text("dummy")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "outside the Git checkout"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=1,
                output_dir=self.base / "dist",
                ed25519_key=in_repo_key,
                ml_dsa_65_key=key2,
                sequence_ledger=self.base / "ledger-chk.json",
            )

        # Missing key rejected
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "Missing"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=1,
                output_dir=self.base / "dist",
                ed25519_key=self.base / "missing.pem",
                ml_dsa_65_key=key2,
                sequence_ledger=self.base / "ledger-chk.json",
            )

    def test_partial_signing_failure_leaves_no_publishable_output(self) -> None:
        repo = self.base / "repo-partial"
        commit = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")
        out_dir = self.base / "out-partial"

        def fail_second_sign(openssl_bin, priv_key, data, work_dir, label):
            if label == "ed25519":
                return b"\x00" * 64
            raise build_release.ReleaseBuildError("simulated ml-dsa-65 failure")

        with mock.patch.object(build_release, "_openssl_sign", side_effect=fail_second_sign):
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "simulated ml-dsa-65 failure"):
                build_release.build_and_sign_release(
                    repo=repo,
                    commit=commit,
                    release_sequence=1,
                    output_dir=out_dir,
                    ed25519_key=key1,
                    ml_dsa_65_key=key2,
                    openssl_bin="/fake/openssl",
                    trusted_keys=_test_fixture_keys(),
                    sequence_ledger=self.base / "ledger-partial.json",
                )
        self.assertFalse(out_dir.exists())

    def test_cross_variant_version_mismatch_rejected(self) -> None:
        repo = self.base / "repo-cross-ver"
        commit = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.6.0", "codex": "1.3.0"})
        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "same version"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=1,
                output_dir=self.base / "out-mismatch",
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                openssl_bin="/fake/openssl",
                trusted_keys=_test_fixture_keys(),
                sequence_ledger=self.base / "ledger-mismatch.json",
            )

    def test_wrong_keys_packaged_pins_and_below_floor_rejected(self) -> None:
        repo = self.base / "repo-pins"
        commit = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        pin_keys = _test_fixture_keys(min_release_sequence=10)
        _write_packaged_pins(repo, pin_keys)
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "add pins")
        commit = _git(repo, "rev-parse", "HEAD").strip()

        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")

        # Below-floor rejected before signing
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "minimum 10"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=9,
                output_dir=self.base / "out-floor",
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                openssl_bin="/fake/openssl",
                sequence_ledger=self.base / "ledger-pins.json",
            )

        # Wrong signing key rejected by packaged pins (no trusted_keys override)
        with (
            mock.patch.object(build_release, "_openssl_sign", side_effect=_make_fake_signer(b"\xaa" * 64, b"\xbb" * 3309)),
            mock.patch.object(signature_verify, "verify_ed25519", return_value=False),
        ):
            with self.assertRaises(rm.ManifestVerificationError):
                build_release.build_and_sign_release(
                    repo=repo,
                    commit=commit,
                    release_sequence=10,
                    output_dir=self.base / "out-wrong-key",
                    ed25519_key=key1,
                    ml_dsa_65_key=key2,
                    openssl_bin="/fake/openssl",
                    sequence_ledger=self.base / "ledger-pins.json",
                )
        self.assertFalse((self.base / "out-wrong-key").exists())

    def test_sequence_ledger_reuse_conflict_and_byte_identical_retry(self) -> None:
        repo = self.base / "repo-ledger"
        commit1 = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")
        ledger = self.base / "ledger.json"
        out1 = self.base / "out1"
        out2 = self.base / "out2"
        out_conflict = self.base / "out-conflict"
        fkeys = _test_fixture_keys()

        calls = {"n": 0}

        def counting_signer(openssl_bin, priv_key, data, work_dir, label):
            calls["n"] += 1
            return (b"\x01" * 64) if label == "ed25519" else (b"\x02" * 3309)

        with (
            mock.patch.object(build_release, "_openssl_sign", side_effect=counting_signer),
            mock.patch.object(signature_verify, "verify_ed25519", return_value=True),
            mock.patch.object(signature_verify, "verify_ml_dsa_65", return_value=True),
        ):
            s1 = build_release.build_and_sign_release(
                repo=repo,
                commit=commit1,
                release_sequence=1,
                output_dir=out1,
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                openssl_bin="/fake/openssl",
                trusted_keys=fkeys,
                sequence_ledger=ledger,
            )
            self.assertFalse(s1["reused"])
            self.assertEqual(calls["n"], 2)
            # Atomic finalization: exactly the 4 public artifacts exist in out1
            expected_names = sorted(
                ["token-usage-release.json", *(h["archive_filename"] for h in s1["hosts"].values())]
            )
            self.assertEqual(sorted(p.name for p in out1.iterdir()), expected_names)
            env_json = json.loads((out1 / "token-usage-release.json").read_text(encoding="utf-8"))
            man = json.loads(base64.b64decode(env_json["manifest_b64"]).decode("utf-8"))
            self.assertEqual(man["transitions_sha256"], hashlib.sha256(b"").hexdigest())

            # Unchanged retry reuses exact original bytes without re-signing
            s2 = build_release.build_and_sign_release(
                repo=repo,
                commit=commit1,
                release_sequence=1,
                output_dir=out2,
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                openssl_bin="/fake/openssl",
                trusted_keys=fkeys,
                sequence_ledger=ledger,
            )
            self.assertTrue(s2["reused"])
            self.assertEqual(calls["n"], 2)
            for name in expected_names:
                self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes())

            # Different commit reusing the same sequence is rejected
            (repo / "agy-plugins" / "token-usage" / "README.md").write_text("changed\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "new commit")
            commit2 = _git(repo, "rev-parse", "HEAD").strip()
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "already recorded"):
                build_release.build_and_sign_release(
                    repo=repo,
                    commit=commit2,
                    release_sequence=1,
                    output_dir=out_conflict,
                    ed25519_key=key1,
                    ml_dsa_65_key=key2,
                    openssl_bin="/fake/openssl",
                    trusted_keys=fkeys,
                    sequence_ledger=ledger,
                )
            self.assertFalse(out_conflict.exists())

    def test_create_key_transition_requires_old_private_keys(self) -> None:
        repo = self.base / "repo-trans"
        _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        present = self.base / "present.pem"
        present.write_text("dummy")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "thunk.org"):
            build_release.create_key_transition(
                repo=repo,
                bootstrap_generation=1,
                from_key_epoch=1,
                to_key_epoch=2,
                not_before_release_seq=45,
                old_ed25519_key=self.base / "missing-old-ed.pem",
                old_ml_dsa_65_key=present,
                new_ed25519_key=present,
                new_ml_dsa_65_key=present,
            )

    def test_build_release_enforces_envelope_capacity_and_epoch_chain(self) -> None:
        repo = self.base / "repo-cap"
        commit = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        key1 = self.base / "ed.pem"
        key2 = self.base / "ml.pem"
        key1.write_text("dummy")
        key2.write_text("dummy")
        # Claiming key_epoch=2 with empty key_transitions fails closed
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "empty key_transitions"):
            build_release.build_and_sign_release(
                repo=repo,
                commit=commit,
                release_sequence=1,
                key_epoch=2,
                output_dir=self.base / "out-ep",
                ed25519_key=key1,
                ml_dsa_65_key=key2,
                openssl_bin="/fake/openssl",
                trusted_keys=_test_fixture_keys(),
                sequence_ledger=self.base / "ep-ledger.json",
            )
        # Oversized serialized envelope fails closed before ledger/finalization
        ledger = self.base / "cap-ledger.json"
        out_cap = self.base / "out-cap"
        with (
            mock.patch.object(build_release, "_openssl_sign", side_effect=_make_fake_signer(b"\x01" * 64, b"\x02" * 3309)),
            mock.patch.object(rm, "MAX_ENVELOPE_BYTES", 128),
        ):
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "MAX_ENVELOPE_BYTES"):
                build_release.build_and_sign_release(
                    repo=repo,
                    commit=commit,
                    release_sequence=1,
                    output_dir=out_cap,
                    ed25519_key=key1,
                    ml_dsa_65_key=key2,
                    openssl_bin="/fake/openssl",
                    trusted_keys=_test_fixture_keys(),
                    sequence_ledger=ledger,
                )
        self.assertFalse(out_cap.exists())
        self.assertFalse(ledger.exists())

    def test_output_dir_preservation_cross_gen_ledger_archive_limits_and_spki_guards(self) -> None:
        import zipfile

        repo = self.base / "repo-safe"
        commit1 = _make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
        keys_dir = self.base / "safe-keys"
        keys_dir.mkdir()
        ed_key = keys_dir / "ed.pem"
        ml_key = keys_dir / "ml.pem"
        ed_key.write_text("dummy-ed")
        ml_key.write_text("dummy-ml")
        ledger = self.base / "authoritative-ledger.json"
        sentinel = keys_dir / "keep-me.txt"
        sentinel.write_text("precious-key-material")

        # 1. Output dir overlapping private keys or containing unrelated files is refused without deleting anything.
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "must not overlap"):
            build_release.build_and_sign_release(
                repo=repo, commit=commit1, release_sequence=10,
                output_dir=keys_dir, ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                sequence_ledger=ledger,
            )
        self.assertTrue(sentinel.is_file())
        self.assertTrue(ed_key.is_file())

        nonempty_out = self.base / "out-nonempty"
        nonempty_out.mkdir()
        (nonempty_out / "unrelated.txt").write_text("keep")
        with (
            mock.patch.object(build_release, "_openssl_sign", side_effect=_make_fake_signer(b"\x11" * 64, b"\x22" * 3309)),
            mock.patch.object(signature_verify, "verify_ed25519", return_value=True),
            mock.patch.object(signature_verify, "verify_ml_dsa_65", return_value=True),
        ):
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "non-matching output directory"):
                build_release.build_and_sign_release(
                    repo=repo, commit=commit1, release_sequence=10,
                    output_dir=nonempty_out, ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                    openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                    sequence_ledger=ledger,
                )
        self.assertEqual((nonempty_out / "unrelated.txt").read_text(), "keep")
        # Wait: ledger was written after snapshot before _publish_dir_nondestructive; use fresh ledger for monotonicity test!
        ledger2 = self.base / "mono-ledger.json"
        out_ok = self.base / "out-ok"
        with (
            mock.patch.object(build_release, "_openssl_sign", side_effect=_make_fake_signer(b"\x11" * 64, b"\x22" * 3309)),
            mock.patch.object(signature_verify, "verify_ed25519", return_value=True),
            mock.patch.object(signature_verify, "verify_ml_dsa_65", return_value=True),
        ):
            build_release.build_and_sign_release(
                repo=repo, commit=commit1, release_sequence=10,
                output_dir=out_ok, ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                sequence_ledger=ledger2,
            )
            # Exact retry into the same matching 4-file directory succeeds unchanged
            retry = build_release.build_and_sign_release(
                repo=repo, commit=commit1, release_sequence=10,
                output_dir=out_ok, ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                sequence_ledger=ledger2,
            )
            self.assertTrue(retry["reused"])

            # Cross-generation sequence reuse (gen 2, seq 10 after gen 1, seq 10) rejected
            gen2_keys = rm.TrustedKeys(2, 1, b"\x11" * 32, b"\x22" * 1952)
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "across all generations"):
                build_release.build_and_sign_release(
                    repo=repo, commit=commit1, release_sequence=10, bootstrap_generation=2,
                    output_dir=self.base / "out-gen2-reuse", ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                    openssl_bin="/fake/openssl", trusted_keys=gen2_keys,
                    sequence_ledger=ledger2,
                )

            # Decreasing sequence (9 after 10) rejected
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "strictly greater"):
                build_release.build_and_sign_release(
                    repo=repo, commit=commit1, release_sequence=9,
                    output_dir=self.base / "out-dec", ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                    openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                    sequence_ledger=ledger2,
                )

            # Reused unified version (1.7.0 at seq 11) rejected
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "Unified version"):
                build_release.build_and_sign_release(
                    repo=repo, commit=commit1, release_sequence=11,
                    output_dir=self.base / "out-same-ver", ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                    openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                    sequence_ledger=ledger2,
                )

        # 2. Symlink output destination rejected
        sym_out = self.base / "out-sym"
        sym_out.symlink_to(out_ok)
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "symlink"):
            build_release.build_and_sign_release(
                repo=repo, commit=commit1, release_sequence=12,
                output_dir=sym_out, ed25519_key=ed_key, ml_dsa_65_key=ml_key,
                openssl_bin="/fake/openssl", trusted_keys=_test_fixture_keys(),
                sequence_ledger=ledger2,
            )

        # 3. SPKI DER prefix validation rejects wrong algorithm / bad prefix
        bad_der = b"\x30" + b"\x00" * 43
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["openssl"], 0, stdout=bad_der, stderr=b"")):
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "SPKI DER"):
                build_release._extract_raw_public_key("/fake/openssl", ed_key, 32)
        good_ed = build_release._ED25519_SPKI_PREFIX + (b"\x42" * 32)
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["openssl"], 0, stdout=good_ed, stderr=b"")):
            self.assertEqual(build_release._extract_raw_public_key("/fake/openssl", ed_key, 32), b"\x42" * 32)

        # 4. Archive exceeding 1,000 files rejected by preflight extraction
        import io as _io

        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i in range(1005):
                zf.writestr(f"pkg/f{i}.txt", "x")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "preflight extraction"):
            build_release._preflight_extract_archive(buf.getvalue(), REPO_ROOT, "many.zip")

        # 5. main() requires --transitions-file outside checkout and JSON array
        bad_tf = repo / "transitions.json"
        bad_tf.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "outside the Git checkout"):
            build_release.main([
                "--repo", str(repo), "--release-sequence", "1",
                "--output-dir", str(self.base / "out-cli"),
                "--sequence-ledger", str(ledger2),
                "--transitions-file", str(bad_tf),
                "--ed25519-key", str(ed_key), "--ml-dsa-65-key", str(ml_key),
            ])
        bad_tf_out = self.base / "bad-transitions.json"
        bad_tf_out.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(build_release.ReleaseBuildError, "JSON array"):
            build_release.main([
                "--repo", str(repo), "--release-sequence", "1",
                "--output-dir", str(self.base / "out-cli"),
                "--sequence-ledger", str(ledger2),
                "--transitions-file", str(bad_tf_out),
                "--ed25519-key", str(ed_key), "--ml-dsa-65-key", str(ml_key),
            ])


if __name__ == "__main__":
    unittest.main()
