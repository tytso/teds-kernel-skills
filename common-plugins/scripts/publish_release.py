#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""End-to-end local release publisher for token-usage.

Automates building, dual-signing, publishing to the source GitHub repository,
mirroring to the three per-harness GitHub repositories, uploading to
thunk.org, and reading back all published assets for byte-for-byte
verification.

Driven by a JSON config file stored outside the Git checkout so private keys,
the authoritative sequence ledger, and the fine-grained GitHub PAT never enter
the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_release as br  # noqa: E402
import mirror_release_assets as mra  # noqa: E402

DEFAULT_CONFIG_PATH = "~/token-usage-signing/release-config.json"
DEFAULT_THUNK_BASE_URL = "https://thunk.org/token-usage"
DEFAULT_RSYNC_BIN = "rsync"
TOKEN_ENV_VAR = "GH_TOKEN"
LEGACY_TOKEN_ENV_VAR = "TOKEN_USAGE_RELEASE_GITHUB_TOKEN"


class PublishReleaseError(RuntimeError):
    """Raised when any step of release publication fails."""


def _resolve_config_path(raw: str, base_dir: Path) -> Path:
    expanded = os.path.expanduser(raw.strip())
    p = Path(expanded)
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def load_release_config(config_path: Path, repo: Path) -> Dict[str, Any]:
    """Load and validate the external JSON release configuration."""
    cpath = Path(os.path.expanduser(str(config_path))).resolve()
    br.ensure_outside_checkout(repo, cpath, "release config file")
    if not cpath.is_file():
        raise PublishReleaseError(f"Release config file not found: {cpath}")
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishReleaseError(f"Could not read release config {cpath}: {exc}") from None
    if not isinstance(raw, dict):
        raise PublishReleaseError(f"Release config {cpath} must be a JSON object")

    base_dir = cpath.parent
    required_paths = ("ed25519_key", "ml_dsa_65_key", "sequence_ledger", "output_base_dir")
    missing = [k for k in required_paths if not isinstance(raw.get(k), str) or not raw[k].strip()]
    if missing:
        raise PublishReleaseError(
            f"Release config {cpath} is missing required path setting(s): {', '.join(missing)}"
        )

    raw_token_file = raw.get("gh_token_file")
    if not (isinstance(raw_token_file, str) and raw_token_file.strip()):
        raw_token_file = raw.get("github_token_file")
    token_file_path = (
        _resolve_config_path(raw_token_file, base_dir)
        if isinstance(raw_token_file, str) and raw_token_file.strip()
        else None
    )

    cfg: Dict[str, Any] = {
        "config_path": cpath,
        "ed25519_key": _resolve_config_path(raw["ed25519_key"], base_dir),
        "ml_dsa_65_key": _resolve_config_path(raw["ml_dsa_65_key"], base_dir),
        "sequence_ledger": _resolve_config_path(raw["sequence_ledger"], base_dir),
        "output_base_dir": _resolve_config_path(raw["output_base_dir"], base_dir),
        "transitions_file": (
            _resolve_config_path(raw["transitions_file"], base_dir)
            if isinstance(raw.get("transitions_file"), str) and raw["transitions_file"].strip()
            else None
        ),
        "gh_token_file": token_file_path,
        "bootstrap_generation": raw.get("bootstrap_generation", 1),
        "key_epoch": raw.get("key_epoch", 1),
        "channel": str(raw.get("channel") or "stable").strip(),
        "source_repo": str(raw.get("source_repo") or mra.SOURCE_REPO).strip(),
        "thunk_rsync_target": str(raw.get("thunk_rsync_target") or "").strip(),
        "thunk_base_url": str(raw.get("thunk_base_url") or DEFAULT_THUNK_BASE_URL).strip().rstrip("/"),
        "openssl_bin": str(raw.get("openssl_bin") or "").strip() or None,
        "rsync_bin": str(raw.get("rsync_bin") or DEFAULT_RSYNC_BIN).strip(),
    }

    for field in ("bootstrap_generation", "key_epoch"):
        val = cfg[field]
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise PublishReleaseError(f"Release config {field} must be a positive integer, got {val!r}")

    for label, key in (
        ("Ed25519 private key", "ed25519_key"),
        ("ML-DSA-65 private key", "ml_dsa_65_key"),
        ("sequence ledger", "sequence_ledger"),
        ("output_base_dir", "output_base_dir"),
        ("transitions file", "transitions_file"),
        ("GitHub token file", "gh_token_file"),
    ):
        val = cfg[key]
        if val is not None:
            br.ensure_outside_checkout(repo, val, label)

    return cfg


def resolve_release_sequence(
    *,
    ledger_path: Path,
    channel: str,
    source_commit: str,
    bootstrap_generation: int,
    key_epoch: int,
    starting_keys: Any,
    transitions: Sequence[Mapping[str, Any]],
    rm: Any,
    explicit_sequence: Optional[int] = None,
) -> Tuple[int, str]:
    """Determine the release_sequence number automatically from sequence-ledger.json.

    Returns ``(sequence_number, human_readable_reason)``.
    """
    floor = int(starting_keys.min_release_sequence)
    if transitions:
        _active, chain_floor, _digests = rm.verify_key_transitions(
            list(transitions),
            root_keys=starting_keys,
            expected_product=rm.PRODUCT_NAME,
        )
        floor = max(floor, int(chain_floor))

    if explicit_sequence is not None:
        if isinstance(explicit_sequence, bool) or not isinstance(explicit_sequence, int) or explicit_sequence < 1:
            raise PublishReleaseError(f"--release-sequence must be a positive integer, got {explicit_sequence!r}")
        return explicit_sequence, f"explicit --release-sequence {explicit_sequence}"

    ledger = br._load_ledger(ledger_path)
    entries = ledger.get("entries") or {}

    # 1. Resume/retry: if this exact commit + generation + epoch + channel was
    #    already recorded in the ledger, reuse its sequence number.
    matching: List[int] = []
    max_seq: Optional[int] = None
    for entry in entries.values():
        if not isinstance(entry, dict) or entry.get("channel") != channel:
            continue
        seq = entry.get("release_sequence")
        if isinstance(seq, int):
            if max_seq is None or seq > max_seq:
                max_seq = seq
            if (
                entry.get("source_commit") == source_commit
                and entry.get("bootstrap_generation") == bootstrap_generation
                and entry.get("key_epoch") == key_epoch
            ):
                matching.append(seq)

    if len(matching) == 1:
        return matching[0], f"reusing existing ledger sequence {matching[0]} for commit {source_commit[:12]}"
    if len(matching) > 1:
        raise PublishReleaseError(
            f"Multiple ledger entries match commit {source_commit[:12]} on channel {channel!r}: "
            f"{sorted(matching)}. Pass --release-sequence explicitly."
        )

    if max_seq is None:
        return floor, f"first release in ledger (floor {floor})"

    next_seq = max(floor, max_seq + 1)
    return next_seq, f"auto-incremented from ledger max {max_seq} -> {next_seq}"


def _read_github_token(cfg: Mapping[str, Any], env: Dict[str, str]) -> str:
    """Resolve the fine-grained GitHub PAT and populate GH_TOKEN in env when read from gh_token_file."""
    tfile = cfg.get("gh_token_file")
    if isinstance(tfile, Path) and tfile.is_file():
        tok = tfile.read_text(encoding="utf-8").strip()
        if not tok:
            raise PublishReleaseError(f"GitHub token file is empty: {tfile}")
        env[TOKEN_ENV_VAR] = tok
        return tok
    for var in (TOKEN_ENV_VAR, LEGACY_TOKEN_ENV_VAR):
        env_tok = (env.get(var) or "").strip()
        if env_tok:
            env[TOKEN_ENV_VAR] = env_tok
            return env_tok
    if isinstance(tfile, Path):
        raise PublishReleaseError(f"GitHub token file not found: {tfile}")
    raise PublishReleaseError(
        f"No GitHub token configured. Set 'gh_token_file' in your release config or export {TOKEN_ENV_VAR}."
    )


def _check_clean_working_tree(repo: Path) -> None:
    status = br._git(repo, "status", "--porcelain")
    if status.strip():
        raise PublishReleaseError(
            "Git working tree has uncommitted changes. Commit or stash them first "
            "(or pass --allow-dirty to package the committed --commit anyway)."
        )


def _extract_unified_version(repo: Path, commit: str) -> str:
    versions: Dict[str, str] = {}
    for host, layout in br.HOST_LAYOUT.items():
        manifest_rel = f"{layout['prefix']}/{layout['manifest']}"
        raw = br._git(repo, "show", f"{commit}:{manifest_rel}")
        data = json.loads(raw)
        ver = str(data.get("version") or "").strip()
        if not ver:
            raise PublishReleaseError(f"{commit}:{manifest_rel} is missing 'version'")
        versions[host] = ver
    if len(set(versions.values())) != 1:
        raise PublishReleaseError(f"Cross-variant version mismatch at {commit[:12]}: {versions}")
    return versions["agy"]


def publish_source_release(
    service: Any,
    *,
    source_repo: str,
    source_tag: str,
    source_commit: str,
    version: str,
    release_sequence: int,
    expected_files: Mapping[str, bytes],
) -> str:
    """Create (or resume/verify) the source GitHub release atomically via draft->verify->publish."""
    existing = service.get_release_by_tag(source_repo, source_tag)
    if existing is not None and not existing.get("draft"):
        assets = service.list_release_assets(source_repo, existing["id"])
        mra._verify_remote_assets(service, assets, expected_files)
        return "already_published"

    draft = mra._find_draft_by_tag(service, source_repo, source_tag)
    if draft is not None:
        release_id = draft["id"]
        status = "resumed_draft"
    else:
        created = service.create_draft_release(
            source_repo,
            tag_name=source_tag,
            target_commitish=source_commit,
            name=f"token-usage v{version}",
            body=f"Signed token-usage v{version} (release sequence {release_sequence}).",
        )
        release_id = created["id"]
        status = "published"

    current_assets = service.list_release_assets(source_repo, release_id)
    for fname, fbytes in expected_files.items():
        already = mra._find_asset(current_assets, fname)
        if already is not None:
            mra._verify_remote_assets(service, [already], {fname: fbytes})
            continue
        ctype = "application/json" if fname.endswith(".json") else "application/zip"
        service.upload_asset(source_repo, release_id, fname, fbytes, ctype)

    uploaded_assets = service.list_release_assets(source_repo, release_id)
    mra._verify_remote_assets(service, uploaded_assets, expected_files)
    service.publish_release(source_repo, release_id, make_latest="true")
    return status


def upload_to_thunk(
    *,
    rsync_bin: str,
    target: str,
    file_paths: Sequence[Path],
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Copy the four release artifacts verbatim to thunk.org via rsync."""
    if not target:
        raise PublishReleaseError(
            "thunk_rsync_target is not set in release config (set it or pass --skip-thunk)."
        )
    cmd = [rsync_bin, "-av", *(str(p) for p in file_paths), target]
    proc = runner(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise PublishReleaseError(f"rsync to {target} failed (exit {proc.returncode}): {detail}")


def _fetch_https_bytes(url: str, max_bytes: int) -> bytes:
    parsed = mra._validate_https_origin(url)
    host = (parsed.hostname or "").lower()
    opener = urllib.request.build_opener(
        mra._SafeMirrorRedirectHandler(allowed_hosts=frozenset({host}))
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "token-usage-publish-release/1.0"},
        method="GET",
    )
    try:
        with opener.open(req, timeout=60) as resp:  # noqa: S310
            return mra._read_bounded(resp, max_bytes, f"Read-back from {url}")
    except urllib.error.HTTPError as exc:
        raise PublishReleaseError(f"Read-back GET {url} failed ({exc.code}): {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise PublishReleaseError(f"Read-back GET {url} failed: {exc.reason}") from None


def verify_mirrors_and_thunk(
    *,
    service: Any,
    version: str,
    hosts_meta: Mapping[str, Mapping[str, Any]],
    expected_files: Mapping[str, bytes],
    thunk_base_url: Optional[str] = None,
    http_fetcher: Callable[[str, int], bytes] = _fetch_https_bytes,
) -> Dict[str, Any]:
    """Read back all three GitHub mirrors (tree_sha + assets) and optionally thunk.org."""
    mirror_tag = f"v{version}"
    verified_mirrors: Dict[str, Dict[str, Any]] = {}
    for host, mirror_repo in mra.MIRROR_REPOS.items():
        expected_tree = hosts_meta[host]["tree_sha"]
        actual_tree = service.get_tag_commit_tree(mirror_repo, mirror_tag)
        if actual_tree != expected_tree:
            raise PublishReleaseError(
                f"Mirror {mirror_repo}@{mirror_tag} tree_sha mismatch: "
                f"got {actual_tree!r}, expected {expected_tree!r}"
            )
        rel = service.get_release_by_tag(mirror_repo, mirror_tag)
        if rel is None or rel.get("draft"):
            raise PublishReleaseError(f"Mirror {mirror_repo} has no published release for {mirror_tag}")
        host_zip = hosts_meta[host]["archive_filename"]
        mirror_expected = {
            mra.ENVELOPE_FILENAME: expected_files[mra.ENVELOPE_FILENAME],
            host_zip: expected_files[host_zip],
        }
        assets = service.list_release_assets(mirror_repo, rel["id"])
        mra._verify_remote_assets(service, assets, mirror_expected)
        verified_mirrors[host] = {
            "repo": mirror_repo,
            "tag": mirror_tag,
            "tree_sha": actual_tree,
            "assets": sorted(mirror_expected.keys()),
        }

    verified_thunk: List[str] = []
    if thunk_base_url:
        base = thunk_base_url.rstrip("/")
        for fname, expected_bytes in expected_files.items():
            url = f"{base}/{urllib.parse.quote(fname)}"
            actual = http_fetcher(url, mra.MAX_ARCHIVE_BYTES + 1)
            if len(actual) != len(expected_bytes) or hashlib.sha256(actual).digest() != hashlib.sha256(expected_bytes).digest():
                raise PublishReleaseError(
                    f"Read-back mismatch from {url}: "
                    f"got {len(actual)} bytes ({hashlib.sha256(actual).hexdigest()[:12]}), "
                    f"expected {len(expected_bytes)} bytes ({hashlib.sha256(expected_bytes).hexdigest()[:12]})"
                )
            verified_thunk.append(url)

    return {"mirrors": verified_mirrors, "thunk_urls": verified_thunk}


def run_publish(
    *,
    repo: Path,
    config_path: Path,
    commit: str = "HEAD",
    explicit_sequence: Optional[int] = None,
    allow_dirty: bool = False,
    dry_run: bool = False,
    build_only: bool = False,
    skip_thunk: bool = False,
    approved_predecessor_file: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    service: Optional[Any] = None,
    rsync_runner: Callable[..., Any] = subprocess.run,
    http_fetcher: Callable[[str, int], bytes] = _fetch_https_bytes,
    trusted_keys: Optional[Any] = None,
    sleeper: Callable[[float], None] = mra.time.sleep,
    out: Any = None,
) -> Dict[str, Any]:
    """Execute the full local release workflow with clear step-by-step output."""
    stream = sys.stdout if out is None else out
    environ = dict(os.environ if env is None else env)
    repo = Path(repo).resolve()

    def log(msg: str) -> None:
        print(msg, file=stream, flush=True)

    log("[1/6] Validating repository, config, and release sequence...")
    cfg = load_release_config(config_path, repo)
    if not allow_dirty:
        _check_clean_working_tree(repo)
    source_commit = br._git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    version = _extract_unified_version(repo, source_commit)
    source_tag = f"token-usage-v{version}"
    output_dir = cfg["output_base_dir"] / source_tag

    rm = br._load_release_manifest_module(Path(__file__).resolve().parents[2])
    starting_keys = (
        trusted_keys
        if trusted_keys is not None
        else br._extract_packaged_trusted_keys(repo, source_commit, rm)
    )
    transitions: List[Dict[str, Any]] = []
    if cfg["transitions_file"] is not None:
        if not cfg["transitions_file"].is_file():
            raise PublishReleaseError(f"Transitions file not found: {cfg['transitions_file']}")
        loaded_t = json.loads(cfg["transitions_file"].read_text(encoding="utf-8"))
        if not isinstance(loaded_t, list):
            raise PublishReleaseError(f"Transitions file {cfg['transitions_file']} must be a JSON array")
        transitions = loaded_t

    release_seq, seq_reason = resolve_release_sequence(
        ledger_path=cfg["sequence_ledger"],
        channel=cfg["channel"],
        source_commit=source_commit,
        bootstrap_generation=cfg["bootstrap_generation"],
        key_epoch=cfg["key_epoch"],
        starting_keys=starting_keys,
        transitions=transitions,
        rm=rm,
        explicit_sequence=explicit_sequence,
    )

    log(f"      Commit:           {source_commit}")
    log(f"      Unified version:  {version} (source tag: {source_tag})")
    log(f"      Release sequence: {release_seq} ({seq_reason})")
    log(f"      Gen / Epoch:      bootstrap_generation={cfg['bootstrap_generation']}, key_epoch={cfg['key_epoch']}")
    log(f"      Output dir:       {output_dir}")
    log(f"      Sequence ledger:  {cfg['sequence_ledger']}")
    if not build_only:
        log(f"      Source repo:      {cfg['source_repo']}")
        if not skip_thunk:
            log(f"      thunk.org target: {cfg['thunk_rsync_target'] or '(NOT SET)'}")
            log(f"      thunk.org URL:    {cfg['thunk_base_url']}")

    if dry_run:
        log("Dry run complete; no files written or published.")
        return {
            "dry_run": True,
            "source_commit": source_commit,
            "version": version,
            "source_tag": source_tag,
            "release_sequence": release_seq,
            "output_dir": str(output_dir),
        }

    # Validate publishing prerequisites before minting a new ledger entry if publishing.
    if not build_only:
        if service is None:
            token = _read_github_token(cfg, environ)
            service = mra.GitHubReleaseService(token=token)
        if not skip_thunk and not cfg["thunk_rsync_target"]:
            raise PublishReleaseError(
                "thunk_rsync_target is not set in release config (set it or pass --skip-thunk)."
            )

    log("[2/6] Building and dual-signing deterministic release artifacts...")
    build_summary = br.build_and_sign_release(
        repo=repo,
        commit=source_commit,
        release_sequence=release_seq,
        output_dir=output_dir,
        ed25519_key=cfg["ed25519_key"],
        ml_dsa_65_key=cfg["ml_dsa_65_key"],
        bootstrap_generation=cfg["bootstrap_generation"],
        key_epoch=cfg["key_epoch"],
        channel=cfg["channel"],
        key_transitions=transitions or None,
        openssl_bin=cfg["openssl_bin"],
        env=environ,
        trusted_keys=starting_keys,
        sequence_ledger=cfg["sequence_ledger"],
        transitions_file=cfg["transitions_file"],
    )
    reused_note = " (reused exact existing ledger snapshot)" if build_summary.get("reused") else ""
    log(f"      Signed artifacts ready in {output_dir}{reused_note}:")

    artifact_names = [
        mra.ENVELOPE_FILENAME,
        *(build_summary["hosts"][h]["archive_filename"] for h in ("agy", "claude", "codex")),
    ]
    expected_files: Dict[str, bytes] = {}
    artifact_paths: List[Path] = []
    for fname in artifact_names:
        fpath = output_dir / fname
        fbytes = fpath.read_bytes()
        expected_files[fname] = fbytes
        artifact_paths.append(fpath)
        log(f"        - {fname} ({len(fbytes)} bytes, sha256={hashlib.sha256(fbytes).hexdigest()[:16]}...)")

    if build_only:
        log("Build-only mode complete; skipping GitHub publication and thunk.org upload.")
        return {
            "build_only": True,
            "source_commit": source_commit,
            "version": version,
            "source_tag": source_tag,
            "release_sequence": release_seq,
            "output_dir": str(output_dir),
            "build": build_summary,
        }

    log(f"[3/6] Publishing source release {source_tag} to {cfg['source_repo']}...")
    src_status = publish_source_release(
        service,
        source_repo=cfg["source_repo"],
        source_tag=source_tag,
        source_commit=source_commit,
        version=version,
        release_sequence=release_seq,
        expected_files=expected_files,
    )
    log(f"      Source release {cfg['source_repo']}@{source_tag}: {src_status}")

    log("[4/6] Mirroring signed assets to agy, claude, and codex repositories...")
    approved_pred = (
        json.loads(Path(approved_predecessor_file).read_text(encoding="utf-8"))
        if approved_predecessor_file is not None
        else None
    )
    mirror_result = mra.mirror_release(
        service,
        source_tag,
        source_repo=cfg["source_repo"],
        trusted_keys=starting_keys,
        approved_predecessor=approved_pred,
        sleeper=sleeper,
    )
    for host, mres in (mirror_result.get("mirrors") or {}).items():
        log(f"      Mirror {mres['repo']}@{mres['tag']}: {mres['status']} (make_latest={mres['make_latest']})")

    if skip_thunk:
        log("[5/6] Skipping thunk.org upload (--skip-thunk).")
    else:
        log(f"[5/6] Uploading signed assets to {cfg['thunk_rsync_target']}...")
        upload_to_thunk(
            rsync_bin=cfg["rsync_bin"],
            target=cfg["thunk_rsync_target"],
            file_paths=artifact_paths,
            runner=rsync_runner,
        )
        log("      Upload to thunk.org complete.")

    log("[6/6] Reading back GitHub mirrors" + ("" if skip_thunk else " and thunk.org") + "...")
    readback = verify_mirrors_and_thunk(
        service=service,
        version=version,
        hosts_meta=build_summary["hosts"],
        expected_files=expected_files,
        thunk_base_url=None if skip_thunk else cfg["thunk_base_url"],
        http_fetcher=http_fetcher,
    )
    for host, info in readback["mirrors"].items():
        log(f"      OK {info['repo']}@{info['tag']}: tree_sha={info['tree_sha'][:12]}... assets byte-identical")
    for url in readback["thunk_urls"]:
        log(f"      OK {url}: byte-identical")

    log("")
    log(f"RELEASE COMPLETE: token-usage v{version} (sequence {release_seq})")
    log("Next step: run one ordinary update check and one compare_thunk=true check on agy, claude, and codex.")

    return {
        "source_commit": source_commit,
        "version": version,
        "source_tag": source_tag,
        "release_sequence": release_seq,
        "output_dir": str(output_dir),
        "source_status": src_status,
        "mirrors": mirror_result,
        "readback": readback,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to release-config.json outside the Git checkout (default: {DEFAULT_CONFIG_PATH})",
    )
    p.add_argument("--repo", default=".", help="Path to teds-kernel-skills Git repository")
    p.add_argument("--commit", default="HEAD", help="Git commit to release (default: HEAD)")
    p.add_argument(
        "--release-sequence",
        type=int,
        default=None,
        help="Optional explicit release_sequence override (default: auto-selected from sequence-ledger.json)",
    )
    p.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow running even when the Git working tree has uncommitted changes",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, commit, version, and next release_sequence without building or publishing",
    )
    p.add_argument(
        "--build-only",
        action="store_true",
        help="Build and dual-sign locally, then stop before publishing to GitHub or thunk.org",
    )
    p.add_argument(
        "--skip-thunk",
        action="store_true",
        help="Publish and verify GitHub source + mirrors, skipping thunk.org upload and read-back",
    )
    p.add_argument(
        "--approved-predecessor-file",
        default="",
        help="Optional JSON file for replacement-pin make_latest promotion in mirror_release_assets.py",
    )
    args = p.parse_args(list(argv) if argv is not None else None)
    try:
        run_publish(
            repo=Path(args.repo),
            config_path=Path(args.config),
            commit=args.commit,
            explicit_sequence=args.release_sequence,
            allow_dirty=args.allow_dirty,
            dry_run=args.dry_run,
            build_only=args.build_only,
            skip_thunk=args.skip_thunk,
            approved_predecessor_file=Path(args.approved_predecessor_file) if args.approved_predecessor_file else None,
        )
    except (PublishReleaseError, br.ReleaseBuildError, mra.MirrorReleaseError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
