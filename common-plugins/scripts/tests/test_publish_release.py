#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Unit tests for common-plugins/scripts/publish_release.py."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for p in (SCRIPTS_DIR, TESTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import build_release as br  # noqa: E402
import mirror_release_assets as mra  # noqa: E402
import publish_release as pr  # noqa: E402
import test_build_release as tbr  # noqa: E402
import test_mirror_release_assets as tmra  # noqa: E402


def _fake_openssl_sign(_openssl: str, _key: Path, _data: bytes, _work: Path, label: str) -> bytes:
    if label == "ed25519":
        return b"\xaa" * 64
    return b"\xbb" * 3309


class PublishReleaseTests(unittest.TestCase):
    def _make_config(
        self,
        sign_dir: Path,
        *,
        thunk_rsync_target: str = "thunk.org:/srv/www/token-usage/",
    ) -> Path:
        sign_dir.mkdir(parents=True, exist_ok=True)
        (sign_dir / "ed25519.pem").write_text("FAKE-ED", encoding="utf-8")
        (sign_dir / "mldsa65.pem").write_text("FAKE-ML", encoding="utf-8")
        (sign_dir / "github-pat.txt").write_text("ghp_test_token_123\n", encoding="utf-8")
        cfg_path = sign_dir / "release-config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "ed25519_key": "ed25519.pem",
                    "ml_dsa_65_key": "mldsa65.pem",
                    "sequence_ledger": "sequence-ledger.json",
                    "output_base_dir": "releases",
                    "gh_token_file": "github-pat.txt",
                    "thunk_rsync_target": thunk_rsync_target,
                    "thunk_base_url": "https://thunk.org/token-usage",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return cfg_path

    def test_config_rejects_paths_inside_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            tbr._make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
            inside_cfg = self._make_config(repo / "signing")
            with self.assertRaisesRegex(br.ReleaseBuildError, "outside the Git checkout"):
                pr.load_release_config(inside_cfg, repo)

    def test_gh_token_file_populates_gh_token_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            tbr._make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
            cfg_path = self._make_config(base / "signing")
            cfg = pr.load_release_config(cfg_path, repo)
            env: dict = {}
            tok = pr._read_github_token(cfg, env)
            self.assertEqual(tok, "ghp_test_token_123")
            self.assertEqual(env["GH_TOKEN"], "ghp_test_token_123")

    def test_symlinked_signing_dir_and_default_config_path(self) -> None:
        self.assertEqual(pr.DEFAULT_CONFIG_PATH, "~/token-usage-signing/release-config.json")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            c1 = tbr._make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
            real_sign = base / "private_volume" / "token-usage-signing"
            self._make_config(real_sign)
            link_sign = base / "token-usage-signing"
            link_sign.symlink_to(real_sign)

            dry = pr.run_publish(
                repo=repo,
                config_path=link_sign / "release-config.json",
                commit=c1,
                dry_run=True,
                trusted_keys=tmra._FIXTURE_KEYS,
                out=io.StringIO(),
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["release_sequence"], 1)
            self.assertEqual(
                Path(dry["output_dir"]),
                (real_sign / "releases" / "token-usage-v1.7.0").resolve(),
            )

    def test_end_to_end_publish_auto_sequence_resume_and_increment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            c1 = tbr._make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
            sign_dir = base / "signing"
            cfg_path = self._make_config(sign_dir)

            svc = tmra.FakeReleaseService()
            thunk_store: dict = {}

            def fake_rsync(cmd, **kwargs):
                # cmd is [rsync, -av, file1, file2, file3, file4, target]
                for src in cmd[2:-1]:
                    p = Path(src)
                    thunk_store[p.name] = p.read_bytes()
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            def fake_fetch(url: str, max_bytes: int) -> bytes:
                fname = url.rsplit("/", 1)[-1]
                return thunk_store[fname]

            # Seed mirror commits matching c1's exact tree SHAs
            for host, mrepo in mra.MIRROR_REPOS.items():
                tree_sha, _ = br._list_git_tree(repo, c1, br.HOST_LAYOUT[host]["prefix"])
                svc.set_commit_polls(mrepo, [[{"sha": f"{host[:2]}" * 20, "commit": {"tree": {"sha": tree_sha}}}]])
                svc.tag_trees[(mrepo, "v1.7.0")] = tree_sha

            p_ed, p_ml = tmra._verified_sigs()
            with mock.patch.object(br, "resolve_openssl", return_value="/fake/openssl"), \
                 mock.patch.object(br, "_openssl_sign", side_effect=_fake_openssl_sign), \
                 p_ed, p_ml:
                # Dry run first
                dry_out = io.StringIO()
                dry = pr.run_publish(
                    repo=repo,
                    config_path=cfg_path,
                    commit=c1,
                    dry_run=True,
                    trusted_keys=tmra._FIXTURE_KEYS,
                    out=dry_out,
                )
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["release_sequence"], 1)
                self.assertFalse((sign_dir / "sequence-ledger.json").exists())

                # Full publish: auto-selects sequence 1
                buf1 = io.StringIO()
                res1 = pr.run_publish(
                    repo=repo,
                    config_path=cfg_path,
                    commit=c1,
                    service=svc,
                    rsync_runner=fake_rsync,
                    http_fetcher=fake_fetch,
                    trusted_keys=tmra._FIXTURE_KEYS,
                    sleeper=lambda _: None,
                    out=buf1,
                )
                self.assertEqual(res1["release_sequence"], 1)
                self.assertEqual(res1["source_status"], "published")
                self.assertEqual(len(res1["readback"]["thunk_urls"]), 4)
                self.assertIn("RELEASE COMPLETE: token-usage v1.7.0 (sequence 1)", buf1.getvalue())

                # Re-running on the same commit automatically reuses sequence 1 (idempotent resume)
                buf2 = io.StringIO()
                res2 = pr.run_publish(
                    repo=repo,
                    config_path=cfg_path,
                    commit=c1,
                    service=svc,
                    rsync_runner=fake_rsync,
                    http_fetcher=fake_fetch,
                    trusted_keys=tmra._FIXTURE_KEYS,
                    sleeper=lambda _: None,
                    out=buf2,
                )
                self.assertEqual(res2["release_sequence"], 1)
                self.assertEqual(res2["source_status"], "already_published")
                self.assertIn("reusing existing ledger sequence 1", buf2.getvalue())

                # Bump to 1.7.1: auto-increments sequence to 2
                c2 = tbr._make_git_fixture(repo, {"agy": "1.7.1", "claude": "1.7.1", "codex": "1.7.1"})
                for host, mrepo in mra.MIRROR_REPOS.items():
                    tree_sha, _ = br._list_git_tree(repo, c2, br.HOST_LAYOUT[host]["prefix"])
                    svc.set_commit_polls(mrepo, [[{"sha": f"{host[0]}2" * 20, "commit": {"tree": {"sha": tree_sha}}}]])
                    svc.tag_trees[(mrepo, "v1.7.1")] = tree_sha

                buf3 = io.StringIO()
                res3 = pr.run_publish(
                    repo=repo,
                    config_path=cfg_path,
                    commit=c2,
                    service=svc,
                    rsync_runner=fake_rsync,
                    http_fetcher=fake_fetch,
                    trusted_keys=tmra._FIXTURE_KEYS,
                    sleeper=lambda _: None,
                    out=buf3,
                )
                self.assertEqual(res3["release_sequence"], 2)
                self.assertIn("auto-incremented from ledger max 1 -> 2", buf3.getvalue())

    def test_aborts_on_dirty_tree_or_thunk_readback_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            c1 = tbr._make_git_fixture(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"})
            sign_dir = base / "signing"
            cfg_path = self._make_config(sign_dir)

            # Dirty working tree rejected unless --allow-dirty
            (repo / "dirty.txt").write_text("oops", encoding="utf-8")
            with self.assertRaisesRegex(pr.PublishReleaseError, "uncommitted changes"):
                pr.run_publish(repo=repo, config_path=cfg_path, commit=c1, dry_run=True, trusted_keys=tmra._FIXTURE_KEYS)
            (repo / "dirty.txt").unlink()

            # Tampered thunk.org read-back fails verification
            svc = tmra.FakeReleaseService()
            for host, mrepo in mra.MIRROR_REPOS.items():
                tree_sha, _ = br._list_git_tree(repo, c1, br.HOST_LAYOUT[host]["prefix"])
                svc.set_commit_polls(mrepo, [[{"sha": f"{host[:2]}" * 20, "commit": {"tree": {"sha": tree_sha}}}]])
                svc.tag_trees[(mrepo, "v1.7.0")] = tree_sha

            p_ed, p_ml = tmra._verified_sigs()
            with mock.patch.object(br, "resolve_openssl", return_value="/fake/openssl"), \
                 mock.patch.object(br, "_openssl_sign", side_effect=_fake_openssl_sign), \
                 p_ed, p_ml:
                with self.assertRaisesRegex(pr.PublishReleaseError, "Read-back mismatch"):
                    pr.run_publish(
                        repo=repo,
                        config_path=cfg_path,
                        commit=c1,
                        service=svc,
                        rsync_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""),
                        http_fetcher=lambda url, max_b: b"corrupted-bytes",
                        trusted_keys=tmra._FIXTURE_KEYS,
                        sleeper=lambda _: None,
                        out=io.StringIO(),
                    )


if __name__ == "__main__":
    unittest.main()
