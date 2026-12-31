#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Developer-side signing round-trip test using real OpenSSL >= 3.5.

Kept outside ``common-plugins/scripts/tests/`` so ordinary test discovery and
CI workflows never depend on OpenSSL 3.5+.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(SCRIPTS_DIR / "tests") not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR / "tests"))

import build_release  # noqa: E402
import test_build_release  # noqa: E402


def main() -> int:
    openssl = build_release.resolve_openssl()
    print(f"Using OpenSSL: {openssl}")
    with tempfile.TemporaryDirectory(prefix="dev-release-sign-test-") as td:
        base = Path(td)
        repo = base / "repo"
        commit = test_build_release._make_git_fixture(
            repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"}
        )
        ed_key = base / "ed25519.pem"
        ml_key = base / "mldsa65.pem"
        subprocess.run([openssl, "genpkey", "-algorithm", "ED25519", "-out", str(ed_key)], check=True)
        subprocess.run([openssl, "genpkey", "-algorithm", "ML-DSA-65", "-out", str(ml_key)], check=True)

        rm = build_release._load_release_manifest_module(SCRIPTS_DIR.parents[1])
        fixture_keys = rm.TrustedKeys(
            bootstrap_generation=1,
            key_epoch=1,
            ed25519_public_key=build_release._extract_raw_public_key(openssl, ed_key, rm.ED25519_PUBLIC_KEY_BYTES),
            ml_dsa_65_public_key=build_release._extract_raw_public_key(openssl, ml_key, rm.ML_DSA_65_PUBLIC_KEY_BYTES),
            min_release_sequence=1,
        )

        out_dir = base / "release-out"
        ledger = base / "release-ledger.json"
        summary = build_release.build_and_sign_release(
            repo=repo,
            commit=commit,
            release_sequence=42,
            output_dir=out_dir,
            ed25519_key=ed_key,
            ml_dsa_65_key=ml_key,
            openssl_bin=openssl,
            trusted_keys=fixture_keys,
            sequence_ledger=ledger,
        )
        assert (out_dir / "token-usage-release.json").is_file()
        assert sorted(p.name for p in out_dir.iterdir()) == sorted([
            "token-usage-release.json",
            *(h["archive_filename"] for h in summary["hosts"].values()),
        ])
        for host, hmeta in summary["hosts"].items():
            zp = out_dir / hmeta["archive_filename"]
            assert zp.is_file(), zp
            assert hashlib.sha256(zp.read_bytes()).hexdigest() == hmeta["archive_sha256"]
        print("Developer OpenSSL 3.5+ build & round-trip verify: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
