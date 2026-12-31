#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""End-to-end rehearsal of dual-signed self-updates across agy, claude, and codex.

Runs strictly inside disposable HOME / CLAUDE_CONFIG_DIR / CODEX_HOME /
TOKEN_USAGE_ROLLUP_DIR sandboxes with pre/post snapshots of real user data
directories. Patches disposable fixture public keys ONLY into a temporary
copy of the plugin tree and separately verifies that the unmodified
production plugin rejects the fixture signatures.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "common-plugins" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_release as br  # noqa: E402

REAL_HOME = Path.home()
WATCHED_DIRS = [
    REAL_HOME / ".gemini" / "config" / "token-usage",
    REAL_HOME / ".gemini" / "config" / "plugins",
    REAL_HOME / ".claude" / "plugins" / "data",
    REAL_HOME / ".codex" / "plugins" / "data",
    REAL_HOME / "Library" / "Application Support" / "token-usage" / "rollups",
    REAL_HOME / ".local" / "share" / "token-usage" / "rollups",
]


def snapshot_real_dirs() -> Dict[str, Any]:
    snap: Dict[str, Any] = {}
    for d in WATCHED_DIRS:
        if not d.exists():
            snap[str(d)] = "MISSING"
            continue
        entries = []
        for root, dirs, files in os.walk(d):
            dirs.sort()
            files.sort()
            for name in dirs + files:
                p = Path(root) / name
                try:
                    st = p.lstat()
                    entries.append((str(p.relative_to(d)), st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns))
                except OSError:
                    entries.append((str(p.relative_to(d)), -1, -1, -1, -1))
        snap[str(d)] = entries
    return snap


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Rehearsal",
        "GIT_AUTHOR_EMAIL": "rehearsal@example.com",
        "GIT_COMMITTER_NAME": "Rehearsal",
        "GIT_COMMITTER_EMAIL": "rehearsal@example.com",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_disposable_repo(repo: Path, versions: Dict[str, str], ed_pub_b64: str, ml_pub_b64: str) -> str:
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init")
    for host, cfg in br.HOST_LAYOUT.items():
        v = versions[host]
        src_variant = REPO_ROOT / cfg["prefix"]
        dst_variant = repo / cfg["prefix"]
        if dst_variant.exists():
            shutil.rmtree(dst_variant)
        shutil.copytree(src_variant, dst_variant, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

        # Patch version in manifest, preferences.py, and ui/app.html
        mpath = dst_variant / cfg["manifest"]
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        mdata["version"] = v
        mpath.write_text(json.dumps(mdata, indent=2) + "\n", encoding="utf-8")

        ppath = dst_variant / "scripts" / "preferences.py"
        ptxt = ppath.read_text(encoding="utf-8")
        for old_v in ("1.7.0", "1.6.0", "1.3.0", "1.7.1", "1.6.1", "1.3.1", "1.7.2", "1.6.2", "1.3.2"):
            ptxt = ptxt.replace(f'PLUGIN_VERSION = "{old_v}"', f'PLUGIN_VERSION = "{v}"')
        ppath.write_text(ptxt, encoding="utf-8")

        hpath = dst_variant / "ui" / "app.html"
        htxt = hpath.read_text(encoding="utf-8")
        for old_v in ("1.7.0", "1.6.0", "1.3.0", "1.7.1", "1.6.1", "1.3.1", "1.7.2", "1.6.2", "1.3.2"):
            htxt = htxt.replace(f'var APP_VERSION = "{old_v}";', f'var APP_VERSION = "{v}";')
        hpath.write_text(htxt, encoding="utf-8")

        # Patch ONLY the disposable copy's release_manifest.py with the disposable fixture keys!
        rmpath = dst_variant / "scripts" / "release_manifest.py"
        rmtxt = rmpath.read_text(encoding="utf-8")
        import re
        rmtxt = re.sub(
            r'PRODUCTION_ED25519_PUBLIC_KEY_B64\s*=\s*"[^"]+"',
            f'PRODUCTION_ED25519_PUBLIC_KEY_B64 = "{ed_pub_b64}"',
            rmtxt,
        )
        rmtxt = re.sub(
            r'PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64\s*=\s*\((?:[^)]+)\)',
            f'PRODUCTION_ML_DSA_65_PUBLIC_KEY_B64 = "{ml_pub_b64}"',
            rmtxt,
            flags=re.S,
        )
        rmpath.write_text(rmtxt, encoding="utf-8")

        # Patch ONLY the disposable copy's self_update.py so real detached
        # `python -I -B` helper subprocesses read signed artifacts from the
        # local rehearsal release directory with outbound network blocked.
        supath = dst_variant / "scripts" / "self_update.py"
        sutxt = supath.read_text(encoding="utf-8")
        marker = "def _fetch_https_only("
        if marker in sutxt and "REHEARSAL_RELEASE_DIR" not in sutxt:
            hook = (
                "def _rehearsal_fetch_if_configured(url: str, max_bytes: int) -> Any:\n"
                "    rdir = os.environ.get('REHEARSAL_RELEASE_DIR', '').strip()\n"
                "    if not rdir:\n"
                "        return None\n"
                "    fname = url.rsplit('/', 1)[-1]\n"
                "    p = Path(rdir) / fname\n"
                "    if not p.is_file():\n"
                "        raise OSError(f'rehearsal 404: {p}')\n"
                "    data = p.read_bytes()\n"
                "    if len(data) > max_bytes:\n"
                "        raise ValueError(f'rehearsal response exceeds {max_bytes} bytes')\n"
                "    return data\n\n\n"
            )
            sutxt = sutxt.replace(marker, hook + marker, 1)
            sutxt = sutxt.replace(
                "    \"\"\"Fetch HTTPS bytes bounded by max_bytes, per-hop origin policy, and monotonic deadline.\"\"\"\n",
                "    \"\"\"Fetch HTTPS bytes bounded by max_bytes, per-hop origin policy, and monotonic deadline.\"\"\"\n"
                "    _rehearsal_data = _rehearsal_fetch_if_configured(url, max_bytes)\n"
                "    if _rehearsal_data is not None:\n"
                "        return _rehearsal_data\n",
                1,
            )
            supath.write_text(sutxt, encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", f"release {versions}")
    return _git(repo, "rev-parse", "HEAD")


def _gen_keypair(openssl: str, td: Path, tag: str) -> Tuple[Path, Path, str, str]:
    ed = td / f"{tag}_ed.pem"
    ml = td / f"{tag}_ml.pem"
    subprocess.run([openssl, "genpkey", "-algorithm", "ED25519", "-out", str(ed)], check=True)
    subprocess.run([openssl, "genpkey", "-algorithm", "ML-DSA-65", "-out", str(ml)], check=True)
    ed_pub = base64.b64encode(br._extract_raw_public_key(openssl, ed, 32)).decode("ascii")
    ml_pub = base64.b64encode(br._extract_raw_public_key(openssl, ml, 1952)).decode("ascii")
    return ed, ml, ed_pub, ml_pub


def _make_fetcher(release_dir: Path):
    def fetch(url: str, max_bytes: int) -> bytes:
        fname = url.rsplit("/", 1)[-1]
        p = release_dir / fname
        if not p.is_file():
            raise OSError(f"404 not found: {fname}")
        return p.read_bytes()
    return fetch


def main() -> int:
    before = snapshot_real_dirs()
    openssl = br.resolve_openssl()
    print(f"OpenSSL: {openssl}")

    with tempfile.TemporaryDirectory(prefix="rehearse-patch12-") as td:
        base = Path(td)
        keys_dir = base / "keys"
        keys_dir.mkdir()
        ed1, ml1, ed1_pub, ml1_pub = _gen_keypair(openssl, keys_dir, "epoch1")
        ed2, ml2, ed2_pub, ml2_pub = _gen_keypair(openssl, keys_dir, "epoch2")

        repo = base / "disposable-repo"
        c1 = _make_disposable_repo(repo, {"agy": "1.7.0", "claude": "1.7.0", "codex": "1.7.0"}, ed1_pub, ml1_pub)
        c2 = _make_disposable_repo(repo, {"agy": "1.7.1", "claude": "1.7.1", "codex": "1.7.1"}, ed1_pub, ml1_pub)
        c3 = _make_disposable_repo(repo, {"agy": "1.7.2", "claude": "1.7.2", "codex": "1.7.2"}, ed1_pub, ml1_pub)

        rel1_dir = base / "rel1"
        rel2_dir = base / "rel2"
        rel3_dir = base / "rel3"
        ledger = base / "rehearsal-ledger.json"
        prod_scripts = str(REPO_ROOT / "agy-plugins" / "token-usage" / "scripts")
        if prod_scripts not in sys.path:
            sys.path.insert(0, prod_scripts)
        import release_manifest as prod_rm

        fixture_keys = prod_rm.TrustedKeys(1, 1, base64.b64decode(ed1_pub), base64.b64decode(ml1_pub))
        t12 = br.create_key_transition(
            repo=repo,
            bootstrap_generation=1,
            from_key_epoch=1,
            to_key_epoch=2,
            not_before_release_seq=44,
            old_ed25519_key=ed1,
            old_ml_dsa_65_key=ml1,
            new_ed25519_key=ed2,
            new_ml_dsa_65_key=ml2,
            openssl_bin=openssl,
        )
        br.build_and_sign_release(
            repo=repo, commit=c1, release_sequence=42, output_dir=rel1_dir,
            ed25519_key=ed1, ml_dsa_65_key=ml1, openssl_bin=openssl,
            trusted_keys=fixture_keys, sequence_ledger=ledger,
        )
        br.build_and_sign_release(
            repo=repo, commit=c2, release_sequence=43, output_dir=rel2_dir,
            ed25519_key=ed1, ml_dsa_65_key=ml1, openssl_bin=openssl,
            trusted_keys=fixture_keys, sequence_ledger=ledger,
        )
        br.build_and_sign_release(
            repo=repo, commit=c3, release_sequence=44, key_epoch=2, key_transitions=[t12],
            output_dir=rel3_dir, ed25519_key=ed2, ml_dsa_65_key=ml2, openssl_bin=openssl,
            trusted_keys=fixture_keys, sequence_ledger=ledger,
        )

        # 1. Verify UNMODIFIED production package rejects fixture signatures!
        prod_keys = prod_rm.production_trusted_keys()
        try:
            prod_rm.verify_release_envelope((rel1_dir / "token-usage-release.json").read_bytes(), host="agy", trusted_keys=prod_keys)
            raise AssertionError("Unmodified production keys MUST reject fixture signatures!")
        except prod_rm.ManifestVerificationError:
            print("Unmodified production package rejected fixture signatures: OK")

        # 2. Measure pure local verification + extraction time (must be << 30s)
        t0 = time.monotonic()
        vr3 = prod_rm.verify_release_envelope((rel3_dir / "token-usage-release.json").read_bytes(), host="agy", trusted_keys=fixture_keys)
        zbytes = (rel3_dir / vr3.host_entry.archive_filename).read_bytes()
        assert hashlib.sha256(zbytes).hexdigest() == vr3.host_entry.archive_sha256
        import self_update as prod_su
        prod_su.safe_extract_zip(zbytes, base / "timing-extract")
        verify_ms = (time.monotonic() - t0) * 1000.0
        print(f"Pure local verify (transition + dual-sig + SHA-256 + safe_extract_zip): {verify_ms:.1f} ms")
        assert verify_ms < 30_000.0, f"Verification exceeded 30s target: {verify_ms:.1f} ms"

        def _wait_for_helper(spath: Path, timeout: float = 30.0) -> Dict[str, Any]:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    st = json.loads(spath.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    st = {}
                if st.get("state") in ("succeeded", "failed"):
                    return st
                time.sleep(0.1)
            raise TimeoutError(f"Detached helper did not finish within {timeout}s")

        # 3. Rehearse real host CLIs with REAL detached `start_update()` child processes
        for host, cli_name, v1, v2, v3 in (
            ("agy", "agy", "1.7.0", "1.7.1", "1.7.2"),
            ("claude", "claude", "1.7.0", "1.7.1", "1.7.2"),
            ("codex", "codex", "1.7.0", "1.7.1", "1.7.2"),
        ):
            cli_bin = shutil.which(cli_name)
            if not cli_bin:
                print(f"[{host}] SKIPPED: {cli_name} not found on PATH")
                continue

            sandbox = base / f"sb-{host}"
            home = sandbox / "home"
            home.mkdir(parents=True)
            rollup_dir = sandbox / "rollups"
            rollup_dir.mkdir()
            state_dir = sandbox / "update-state"
            sb_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "CLAUDE_CONFIG_DIR": str(home / ".claude"),
                "CODEX_HOME": str(home / ".codex"),
                "TOKEN_USAGE_ROLLUP_DIR": str(rollup_dir),
                "TOKEN_USAGE_UPDATE_STATE_DIR": str(state_dir),
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "ALL_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "",
                "GIT_TERMINAL_PROMPT": "0",
            }

            # Initial install of v1 from rel1_dir zip
            v1_zip = rel1_dir / f"{host}-token-usage-{v1}.zip"
            v1_extract = prod_su.safe_extract_zip(v1_zip.read_bytes(), sandbox / "init-v1")
            if host == "agy":
                subprocess.run([cli_bin, "plugin", "install", str(v1_extract)], env=sb_env, check=True, capture_output=True)
                installed_root = home / ".gemini" / "config" / "plugins" / "token-usage"
            elif host == "claude":
                mp = home / ".claude" / "plugins" / "local-marketplaces" / "teds-token-usage"
                r1 = mp / "releases" / f"42-{v1}"
                shutil.copytree(v1_extract, r1)
                (mp / ".claude-plugin").mkdir(parents=True, exist_ok=True)
                (mp / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
                    "name": "teds-token-usage", "owner": {"name": "Test"},
                    "plugins": [{"name": "token-usage", "source": f"./releases/42-{v1}", "version": v1}],
                }))
                subprocess.run([cli_bin, "plugin", "marketplace", "add", str(mp)], env=sb_env, check=True, capture_output=True)
                subprocess.run([cli_bin, "plugin", "install", "token-usage@teds-token-usage"], env=sb_env, check=True, capture_output=True)
                installed_root = r1
                cdata = home / ".claude" / "plugins" / "data" / "token-usage-teds-token-usage"
                cdata.mkdir(parents=True, exist_ok=True)
                (cdata / "history_index.sqlite3").write_text("precious-claude-history")
            else:
                mp = home / ".codex" / "plugins" / "local-marketplaces" / "teds-token-usage"
                shutil.copytree(v1_extract, mp)
                subprocess.run([cli_bin, "plugin", "marketplace", "add", str(mp)], env=sb_env, check=True, capture_output=True)
                subprocess.run([cli_bin, "plugin", "add", "token-usage@teds-token-usage"], env=sb_env, check=True, capture_output=True)
                installed_root = home / ".codex" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / v1

            import importlib.util

            for step_label, rdir, target_v in (("v1->v2", rel2_dir, v2), ("v2->v3(key-transition)", rel3_dir, v3)):
                spec = importlib.util.spec_from_file_location(f"su_{host}_{target_v}", str(installed_root / "scripts" / "self_update.py"))
                assert spec and spec.loader
                su_mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(su_mod)

                step_env = {**sb_env, "REHEARSAL_RELEASE_DIR": str(rdir)}
                spath = state_dir / "status.json"
                old_env = dict(os.environ)
                os.environ.clear()
                os.environ.update(step_env)
                try:
                    # First test approval-mismatch abort via REAL detached start_update() child process
                    if step_label == "v1->v2":
                        res_bad = su_mod.start_update(
                            host, installed_root, env=step_env, expected_manifest_sha256="0" * 64
                        )
                        assert res_bad.get("started"), f"{host}: mismatch start_update failed: {res_bad}"
                        st_bad = _wait_for_helper(spath)
                        assert st_bad["state"] == "failed" and "changed after approval" in st_bad["message"], st_bad

                    # Now run the REAL detached verified upgrade!
                    res = su_mod.start_update(host, installed_root, env=step_env)
                    assert res.get("started"), f"{host} {step_label} start_update failed: {res}"
                    st = _wait_for_helper(spath)
                    assert st["state"] == "succeeded", f"{host} {step_label} failed: {st}"
                    assert st["to_version"] == target_v, st
                finally:
                    os.environ.clear()
                    os.environ.update(old_env)

                # Confirm trust store persisted expected sequence and epoch
                trust_data = json.loads((state_dir / "release-trust.json").read_text(encoding="utf-8"))
                t_entry = trust_data["entries"][f"{host}:stable"]
                expected_seq = 43 if target_v == v2 else 44
                expected_ep = 1 if target_v == v2 else 2
                assert t_entry["highest_release_sequence"] == expected_seq, t_entry
                assert t_entry["current_key_epoch"] == expected_ep, t_entry

                if host == "claude":
                    hist = home / ".claude" / "plugins" / "data" / "token-usage-teds-token-usage" / "history_index.sqlite3"
                    assert hist.read_text() == "precious-claude-history", "CLAUDE_PLUGIN_DATA lost!"
                    installed_root = home / ".claude" / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases" / f"{expected_seq}-{target_v}"
                elif host == "codex":
                    installed_root = home / ".codex" / "plugins" / "cache" / "teds-token-usage" / "token-usage" / target_v

            print(f"[{host}] Detached start_update() rehearsal v1 ({v1}) -> v2 ({v2}) -> v3 ({v3}, key transition) + mismatch abort: OK")

    after = snapshot_real_dirs()
    assert before == after, "REAL USER DIRECTORIES CHANGED!"
    print("REAL USER DIRECTORIES UNTOUCHED: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
