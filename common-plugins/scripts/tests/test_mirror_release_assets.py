#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Offline unit tests for common-plugins/scripts/mirror_release_assets.py and its workflow."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS_DIR.parent.parent
PLUGIN_SCRIPTS_DIR = REPO_ROOT / "agy-plugins" / "token-usage" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(PLUGIN_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SCRIPTS_DIR))

import mirror_release_assets as mra  # noqa: E402
import release_manifest as rm  # noqa: E402
import signature_verify  # noqa: E402

_FIXTURE_KEYS = rm.TrustedKeys(1, 1, b"\x11" * 32, b"\x22" * 1952)


class FakeReleaseService:
    """In-memory GitHub Releases & Commits service for offline mirror tests."""

    def __init__(self) -> None:
        self.releases: Dict[tuple, Dict[str, Any]] = {}
        self.releases_by_id: Dict[tuple, Dict[str, Any]] = {}
        self.latest_by_repo: Dict[str, Dict[str, Any]] = {}
        self.tag_trees: Dict[tuple, str] = {}
        self.commit_trees: Dict[tuple, str] = {}
        self.assets_data: Dict[str, bytes] = {}
        self.commits: Dict[str, List[List[Dict[str, Any]]]] = {}
        self.upload_calls: List[tuple] = []
        self.publish_calls: List[tuple] = []
        self.next_id = 1
        self.fail_upload_for: Optional[str] = None
        self.corrupt_upload_for: Optional[str] = None
        self.fail_download_for: Optional[str] = None

    def seed_source_release(
        self,
        repo: str,
        tag: str,
        files: Dict[str, bytes],
        *,
        draft: bool = False,
        prerelease: bool = False,
    ) -> None:
        assets = []
        for name, data in files.items():
            url = f"fake://{repo}/{tag}/{name}"
            self.assets_data[url] = data
            assets.append({"name": name, "size": len(data), "url": url})
        rel = {
            "id": self.next_id,
            "tag_name": tag,
            "draft": draft,
            "prerelease": prerelease,
            "assets": assets,
        }
        self.next_id += 1
        self.releases[(repo, tag)] = rel
        self.releases_by_id[(repo, rel["id"])] = rel

    def seed_draft_release(self, repo: str, tag: str, tree_sha: str, files: Dict[str, bytes], *, commit_sha: Optional[str] = None) -> int:
        rid = self.next_id
        self.next_id += 1
        csha = commit_sha or ("cc" * 20)
        assets = []
        for name, data in files.items():
            url = f"fake://{repo}/draft-{rid}/{name}"
            self.assets_data[url] = data
            assets.append({"name": name, "size": len(data), "url": url})
        rel = {
            "id": rid,
            "tag_name": tag,
            "target_commitish": csha,
            "draft": True,
            "prerelease": False,
            "assets": assets,
        }
        self.releases[(repo, tag)] = rel
        self.releases_by_id[(repo, rid)] = rel
        self.commit_trees[(repo, csha)] = tree_sha
        return rid

    def set_commit_polls(self, repo: str, polls: List[List[Dict[str, Any]]]) -> None:
        self.commits[repo] = list(polls)
        for batch in polls:
            for c in batch:
                sha = c.get("sha")
                tsha = ((c.get("commit") or {}).get("tree") or {}).get("sha")
                if isinstance(sha, str) and isinstance(tsha, str):
                    self.commit_trees[(repo, sha)] = tsha

    def get_release_by_tag(self, repo: str, tag: str) -> Optional[Dict[str, Any]]:
        # Match real GitHub REST API: /releases/tags/{tag} returns 404 (None) for drafts.
        rel = self.releases.get((repo, tag))
        if rel is None or rel.get("draft"):
            return None
        return rel

    def list_releases(self, repo: str, *, per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        all_rels = [r for (rrepo, _rid), r in self.releases_by_id.items() if rrepo == repo]
        start = (page - 1) * per_page
        return all_rels[start : start + per_page]

    def get_latest_release(self, repo: str) -> Optional[Dict[str, Any]]:
        return self.latest_by_repo.get(repo)

    def get_tag_commit_tree(self, repo: str, tag: str) -> Optional[str]:
        return self.tag_trees.get((repo, tag))

    def get_commit_tree(self, repo: str, commitish: str) -> Optional[str]:
        return self.commit_trees.get((repo, commitish))

    def download_asset(self, url: str) -> bytes:
        if self.fail_download_for and self.fail_download_for in url:
            raise OSError("transient download error")
        return self.assets_data[url]

    def list_recent_commits(self, repo: str, branch: str = "main", per_page: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        polls = self.commits.get(repo, [])
        if not polls:
            return []
        if len(polls) > 1:
            return polls.pop(0)
        return polls[0] if page == 1 else []

    def create_draft_release(
        self, repo: str, *, tag_name: str, target_commitish: str, name: str, body: str
    ) -> Dict[str, Any]:
        rid = self.next_id
        self.next_id += 1
        rel = {
            "id": rid,
            "tag_name": tag_name,
            "target_commitish": target_commitish,
            "name": name,
            "body": body,
            "draft": True,
            "assets": [],
        }
        self.releases[(repo, tag_name)] = rel
        self.releases_by_id[(repo, rid)] = rel
        return rel

    def upload_asset(
        self, repo: str, release_id: Any, filename: str, data: bytes, content_type: str
    ) -> Dict[str, Any]:
        self.upload_calls.append((repo, release_id, filename))
        if self.fail_upload_for == f"{repo}:{filename}":
            raise RuntimeError("simulated upload failure")
        stored = (
            data[:-1] + bytes([data[-1] ^ 0xFF])
            if self.corrupt_upload_for == f"{repo}:{filename}"
            else data
        )
        url = f"fake://{repo}/rel-{release_id}/{filename}"
        self.assets_data[url] = stored
        asset = {"name": filename, "size": len(stored), "url": url}
        self.releases_by_id[(repo, release_id)]["assets"].append(asset)
        return asset

    def list_release_assets(self, repo: str, release_id: Any) -> List[Dict[str, Any]]:
        return list(self.releases_by_id[(repo, release_id)]["assets"])

    def publish_release(self, repo: str, release_id: Any, *, make_latest: str = "true") -> Dict[str, Any]:
        self.publish_calls.append((repo, release_id, make_latest))
        rel = self.releases_by_id[(repo, release_id)]
        rel["draft"] = False
        self.releases[(repo, rel["tag_name"])] = rel
        if make_latest == "true":
            self.latest_by_repo[repo] = rel
        return rel


def _make_source_bundle(
    version: str = "1.7.0",
    seq: int = 42,
    host_versions: Optional[Dict[str, str]] = None,
    bootstrap_generation: int = 1,
    salt: str = "",
):
    hvers = host_versions or {"agy": version, "claude": version, "codex": version}
    zips = {
        "agy": (f"agy-token-usage-{hvers['agy']}.zip", f"PK\x03\x04agy-{hvers['agy']}{salt}".encode(), hvers["agy"], "1" * 40),
        "claude": (f"claude-token-usage-{hvers['claude']}.zip", f"PK\x03\x04claude-{hvers['claude']}{salt}".encode(), hvers["claude"], "2" * 40),
        "codex": (f"codex-token-usage-{hvers['codex']}.zip", f"PK\x03\x04codex-{hvers['codex']}{salt}".encode(), hvers["codex"], "3" * 40),
    }
    manifest = {
        "format": rm.MANIFEST_FORMAT,
        "product": rm.PRODUCT_NAME,
        "channel": rm.DEFAULT_CHANNEL,
        "bootstrap_generation": bootstrap_generation,
        "key_epoch": 1,
        "release_sequence": seq,
        "source_commit": "a" * 40,
        "transitions_sha256": hashlib.sha256(b"").hexdigest(),
        "hosts": {
            h: {
                "tree_sha": tsha,
                "version": ver,
                "archive_filename": fname,
                "archive_size": len(data),
                "archive_sha256": hashlib.sha256(data).hexdigest(),
            }
            for h, (fname, data, ver, tsha) in zips.items()
        },
    }
    envelope = {
        "format": rm.ENVELOPE_FORMAT,
        "manifest_b64": base64.b64encode(json.dumps(manifest).encode("utf-8")).decode("ascii"),
        "signatures": {
            "ed25519": base64.b64encode(b"\x01" * 64).decode("ascii"),
            "ml-dsa-65": base64.b64encode(b"\x02" * 3309).decode("ascii"),
        },
        "key_transitions": [],
    }
    envelope_bytes = (json.dumps(envelope, indent=2) + "\n").encode("utf-8")
    files = {mra.ENVELOPE_FILENAME: envelope_bytes}
    for fname, data, _ver, _tsha in zips.values():
        files[fname] = data
    return files, envelope_bytes, zips


def _verified_sigs():
    return (
        mock.patch.object(signature_verify, "verify_ed25519", return_value=True),
        mock.patch.object(signature_verify, "verify_ml_dsa_65", return_value=True),
    )


class TestMirrorReleaseAssets(unittest.TestCase):
    def test_unrelated_and_prerelease_tags_skipped(self) -> None:
        svc = FakeReleaseService()
        res = mra.mirror_release(svc, "v0.1.0-other", trusted_keys=_FIXTURE_KEYS)
        self.assertTrue(res["skipped"])

        files, _, _ = _make_source_bundle("1.7.0", 42)
        svc.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", files, prerelease=True)
        res_pre = mra.mirror_release(svc, "token-usage-v1.7.0", trusted_keys=_FIXTURE_KEYS)
        self.assertTrue(res_pre["skipped"])

    def test_unified_tags_upgrade_and_delayed_older_release_no_latest_regression(self) -> None:
        svc = FakeReleaseService()
        f170, env170, z170 = _make_source_bundle("1.7.0", 42)
        f171, env171, z171 = _make_source_bundle("1.7.1", 43)
        svc.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
        svc.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.1", f171)

        for host, repo in mra.MIRROR_REPOS.items():
            svc.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])

        p1, p2 = _verified_sigs()
        with p1, p2:
            # 1.7.0 -> 1.7.1 promotes latest on each mirror
            out1 = mra.mirror_release(svc, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            for h in mra.MIRROR_REPOS:
                self.assertEqual(out1["mirrors"][h]["make_latest"], "true")
            out2 = mra.mirror_release(svc, "token-usage-v1.7.1", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            for h in mra.MIRROR_REPOS:
                self.assertEqual(out2["mirrors"][h]["make_latest"], "true")

            # Idempotent rerun of 1.7.1
            rerun = mra.mirror_release(svc, "token-usage-v1.7.1", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            for h in mra.MIRROR_REPOS:
                self.assertEqual(rerun["mirrors"][h]["status"], "already_published")

            # Delayed 1.7.0 published after 1.7.1 on a fresh mirror MUST pass make_latest="false"
            svc_delay = FakeReleaseService()
            svc_delay.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_delay.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.1", f171)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_delay.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z171[host][3]}}}]])
            mra.mirror_release(svc_delay, "token-usage-v1.7.1", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            out_delayed = mra.mirror_release(
                svc_delay, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS
            )
            for h in mra.MIRROR_REPOS:
                self.assertEqual(out_delayed["mirrors"][h]["make_latest"], "false")

    def test_mismatched_source_tag_wrong_tree_and_partial_draft_resume(self) -> None:
        svc = FakeReleaseService()
        f170, env170, z170 = _make_source_bundle("1.7.0", 42)
        svc.seed_source_release(mra.SOURCE_REPO, "token-usage-v9.9.9", f170)
        p1, p2 = _verified_sigs()
        with p1, p2:
            with self.assertRaisesRegex(mra.MirrorReleaseError, "Source tag"):
                mra.mirror_release(svc, "token-usage-v9.9.9", trusted_keys=_FIXTURE_KEYS)

            # Wrong-tree existing tag refused
            svc2 = FakeReleaseService()
            svc2.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc2.tag_trees[("tytso/agy-token-usage", "v1.7.0")] = "f" * 40
            for host, repo in mra.MIRROR_REPOS.items():
                svc2.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "points to tree"):
                mra.mirror_release(svc2, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)

            # Partial draft resume uploads only missing .zip and publishes cleanly
            svc3 = FakeReleaseService()
            svc3.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc3.seed_draft_release(
                "tytso/agy-token-usage", "v1.7.0", z170["agy"][3], {mra.ENVELOPE_FILENAME: env170}
            )
            for host, repo in mra.MIRROR_REPOS.items():
                svc3.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            res3 = mra.mirror_release(svc3, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            self.assertEqual(res3["mirrors"]["agy"]["status"], "resumed_draft")
            agy_uploads = [u[2] for u in svc3.upload_calls if u[0] == "tytso/agy-token-usage"]
            self.assertEqual(agy_uploads, [z170["agy"][0]])

    def test_cross_origin_redirect_strips_auth_and_bounded_reads(self) -> None:
        handler = mra._SafeMirrorRedirectHandler(allowed_hosts=mra.ALLOWED_ASSET_REDIRECT_HOSTS)
        req = urllib.request.Request("https://api.github.com/repos/tytso/agy-token-usage/releases/assets/1")
        req.add_unredirected_header("Authorization", "Bearer top-secret")
        req.add_header("Cookie", "session=abc")
        redir = handler.redirect_request(
            req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob/123"
        )
        assert redir is not None
        self.assertIsNone(redir.get_header("Authorization"))
        self.assertIsNone(redir.get_header("Cookie"))

        with self.assertRaisesRegex(urllib.error.URLError, "disallowed host"):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

        # Initial disallowed origin refused
        with self.assertRaisesRegex(mra.MirrorReleaseError, "disallowed host"):
            mra.GitHubReleaseService("tok", api_base="https://evil.example")

        # Bounded read rejects oversized stream
        with self.assertRaisesRegex(mra.MirrorReleaseError, "exceeds maximum size"):
            mra._read_bounded(io.BytesIO(b"x" * 100), 50, "test asset")

    def test_workflow_hardening_and_ci_path_filter(self) -> None:
        wf = (REPO_ROOT / ".github" / "workflows" / "mirror-token-usage-release.yaml").read_text(encoding="utf-8")
        self.assertIn("contents: read", wf)
        self.assertIn("concurrency:", wf)
        self.assertIn("github.event.release.draft == false", wf)
        self.assertIn("github.event.release.prerelease == false", wf)
        self.assertIn("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", wf)
        self.assertIn("actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97", wf)
        self.assertIn("MIRROR_TOKEN: ${{ secrets.MIRROR_TOKEN }}", wf)
        self.assertNotIn("x-access-token:${MIRROR_TOKEN}", wf)
        ci_wf = (REPO_ROOT / ".github" / "workflows" / "check-model-catalog.yaml").read_text(encoding="utf-8")
        self.assertIn(".github/workflows/mirror-token-usage-release.yaml", ci_wf)

    def test_draft_pagination_ambiguity_wrong_target_reconcile_and_predecessor_bound_promotion(self) -> None:
        p1, p2 = _verified_sigs()
        with p1, p2:
            # 1. Ambiguous drafts for same tag refused
            svc_amb = FakeReleaseService()
            f170, env170, z170 = _make_source_bundle("1.7.0", 42)
            svc_amb.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_amb.seed_draft_release("tytso/agy-token-usage", "v1.7.0", z170["agy"][3], {}, commit_sha="11" * 20)
            svc_amb.seed_draft_release("tytso/agy-token-usage", "v1.7.0", z170["agy"][3], {}, commit_sha="22" * 20)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_amb.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "Ambiguous draft"):
                mra.mirror_release(svc_amb, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)

            # 2. Draft targeting wrong tree_sha refused even when no tag exists yet
            svc_bad_draft = FakeReleaseService()
            svc_bad_draft.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_bad_draft.seed_draft_release("tytso/agy-token-usage", "v1.7.0", "f" * 40, {}, commit_sha="dd" * 20)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_bad_draft.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "targets tree"):
                mra.mirror_release(svc_bad_draft, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)

            # 3. Draft on page 2 (>100 releases) is located and resumed cleanly
            svc_pg = FakeReleaseService()
            svc_pg.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            for i in range(105):
                svc_pg.releases_by_id[("tytso/agy-token-usage", 1000 + i)] = {
                    "id": 1000 + i, "tag_name": f"v0.0.{i}", "draft": False, "assets": []
                }
            svc_pg.seed_draft_release(
                "tytso/agy-token-usage", "v1.7.0", z170["agy"][3], {mra.ENVELOPE_FILENAME: env170}, commit_sha="ee" * 20
            )
            for host, repo in mra.MIRROR_REPOS.items():
                svc_pg.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            res_pg = mra.mirror_release(svc_pg, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            self.assertEqual(res_pg["mirrors"]["agy"]["status"], "resumed_draft")

            # 4. Already-published release whose make_latest failed previously gets reconciled
            f171, env171, z171 = _make_source_bundle("1.7.1", 43)
            svc_pg.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.1", f171)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_pg.set_commit_polls(repo, [[{"sha": "bb" * 20, "commit": {"tree": {"sha": z171[host][3]}}}]])
            # Publish 1.7.1 with make_latest="false" manually, then rerun mirror_release
            rel_171 = svc_pg.create_draft_release(
                "tytso/agy-token-usage", tag_name="v1.7.1", target_commitish="bb" * 20, name="1.7.1", body=""
            )
            svc_pg.upload_asset("tytso/agy-token-usage", rel_171["id"], mra.ENVELOPE_FILENAME, env171, "application/json")
            svc_pg.upload_asset("tytso/agy-token-usage", rel_171["id"], z171["agy"][0], z171["agy"][1], "application/zip")
            svc_pg.publish_release("tytso/agy-token-usage", rel_171["id"], make_latest="false")
            self.assertNotEqual(svc_pg.latest_by_repo["tytso/agy-token-usage"]["id"], rel_171["id"])
            rec = mra.mirror_release(svc_pg, "token-usage-v1.7.1", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            self.assertEqual(rec["mirrors"]["agy"]["status"], "already_published")
            self.assertEqual(svc_pg.latest_by_repo["tytso/agy-token-usage"]["id"], rel_171["id"])

            # 5. Equal-sequence digest conflict rejected
            f171_bad, _env171_bad, _ = _make_source_bundle("1.7.2", 43, salt="fork")
            svc_pg.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.2", f171_bad)
            with self.assertRaisesRegex(mra.MirrorReleaseError, "Equal-sequence digest conflict"):
                mra.mirror_release(svc_pg, "token-usage-v1.7.2", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)

            # 6. Generation-2 replacement pin: refused WITHOUT binding, promoted WITH exact binding
            gen2_keys = rm.TrustedKeys(2, 1, b"\x55" * 32, b"\x66" * 1952)
            f200, env200, z200 = _make_source_bundle("2.0.0", 50, bootstrap_generation=2)
            svc_gen = FakeReleaseService()
            svc_gen.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_gen.seed_source_release(mra.SOURCE_REPO, "token-usage-v2.0.0", f200)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_gen.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            mra.mirror_release(svc_gen, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_gen.set_commit_polls(repo, [[{"sha": "ff" * 20, "commit": {"tree": {"sha": z200[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "no reviewed predecessor binding"):
                mra.mirror_release(svc_gen, "token-usage-v2.0.0", sleeper=lambda _: None, trusted_keys=gen2_keys)

            # With exact reviewed predecessor binding -> promoted to latest!
            v200_agy = rm.verify_release_envelope(env200, host="agy", trusted_keys=gen2_keys)
            pred_sha = hashlib.sha256(env170).hexdigest()
            binding = {
                host: {
                    "repo": repo,
                    "predecessor_sequence": 42,
                    "predecessor_envelope_sha256": pred_sha,
                    "successor_manifest_sha256": v200_agy.manifest_sha256,
                }
                for host, repo in mra.MIRROR_REPOS.items()
            }
            out_g2 = mra.mirror_release(
                svc_gen, "token-usage-v2.0.0", sleeper=lambda _: None,
                trusted_keys=gen2_keys, approved_predecessor=binding,
            )
            for h in mra.MIRROR_REPOS:
                self.assertEqual(out_g2["mirrors"][h]["make_latest"], "true")

            # Second gen-2 release (seq 51) promotes normally without needing binding!
            f201, _env201, z201 = _make_source_bundle("2.0.1", 51, bootstrap_generation=2)
            svc_gen.seed_source_release(mra.SOURCE_REPO, "token-usage-v2.0.1", f201)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_gen.set_commit_polls(repo, [[{"sha": "99" * 20, "commit": {"tree": {"sha": z201[host][3]}}}]])
            out_g2b = mra.mirror_release(svc_gen, "token-usage-v2.0.1", sleeper=lambda _: None, trusted_keys=gen2_keys)
            for h in mra.MIRROR_REPOS:
                self.assertEqual(out_g2b["mirrors"][h]["make_latest"], "true")

            # 7. Missing incumbent envelope fails visibly (never falls through to make_latest="true")
            svc_miss = FakeReleaseService()
            svc_miss.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_miss.releases_by_id[("tytso/agy-token-usage", 999)] = {"id": 999, "assets": []}
            svc_miss.latest_by_repo["tytso/agy-token-usage"] = svc_miss.releases_by_id[("tytso/agy-token-usage", 999)]
            for host, repo in mra.MIRROR_REPOS.items():
                svc_miss.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "missing token-usage-release.json"):
                mra.mirror_release(svc_miss, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)

            # 8. Transient download failure on incumbent fails visibly
            svc_dl = FakeReleaseService()
            svc_dl.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.0", f170)
            svc_dl.seed_source_release(mra.SOURCE_REPO, "token-usage-v1.7.1", f171)
            for host, repo in mra.MIRROR_REPOS.items():
                svc_dl.set_commit_polls(repo, [[{"sha": "aa" * 20, "commit": {"tree": {"sha": z170[host][3]}}}]])
            mra.mirror_release(svc_dl, "token-usage-v1.7.0", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)
            agy_latest = svc_dl.latest_by_repo["tytso/agy-token-usage"]
            env_asset = next(a for a in agy_latest["assets"] if a["name"] == mra.ENVELOPE_FILENAME)
            svc_dl.fail_download_for = env_asset["url"]
            for host, repo in mra.MIRROR_REPOS.items():
                svc_dl.set_commit_polls(repo, [[{"sha": "bb" * 20, "commit": {"tree": {"sha": z171[host][3]}}}]])
            with self.assertRaisesRegex(mra.MirrorReleaseError, "transient download error"):
                mra.mirror_release(svc_dl, "token-usage-v1.7.1", sleeper=lambda _: None, trusted_keys=_FIXTURE_KEYS)


if __name__ == "__main__":
    unittest.main()
