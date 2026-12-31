#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
"""Standalone admin CLI and interactive wizard for the Antigravity token-usage plugin.

Never exposed as an MCP tool and never pre-approved in skill rules.  Manages:
- Unified rollup opt-in/opt-out, profile labels, and manual/background exports
- Per-profile host overrides (host.json, written atomically at 0600)
- Prompt excerpt policy and status-line / hook toggles
- Clean uninstall preparation (prepare-uninstall)
- Optional PATH launcher (install-cli -> token-usage-ctl) with post-uninstall cleanup fallback

Zero dependencies: Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import secrets
import shlex
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import AbstractSet, Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import history_index  # noqa: E402
import preferences  # noqa: E402
import token_usage  # noqa: E402
import unified_rollup  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

HARNESS = "agy"
BACKGROUND_DEBOUNCE_SECONDS = 60.0
LAST_EXPORT_STAMP_NAME = ".last_rollup_export"
LAST_EXPORT_FAIL_STAMP_NAME = ".last_rollup_export_fail"
EXPORT_LOCK_NAME = ".rollup_export.lock"
LAUNCHER_NAME = "token-usage-ctl"
LAUNCHER_MARKER = "# token-usage-ctl managed launcher v1"

_KNOWN_SUBCOMMANDS = frozenset(
    {
        "enable-unified",
        "disable-unified",
        "set-label",
        "clear-label",
        "set-host",
        "export-rollup",
        "list-rollups",
        "delete-rollup",
        "print-rollup-env",
        "prepare-uninstall",
        "install-cli",
        "--export-rollup",
        "--list-rollups",
        "--delete-rollup",
        "--prepare-uninstall",
        "--install-cli",
        "--print-rollup-env",
    }
)

# Strict allowlist of plugin-owned files and subdirectories removed by --remove-state.
_OWNED_STATE_FILES = frozenset(
    {
        "preferences.json",
        "host.json",
        ".settings.lock",
        ".index_refresh.lock",
        ".rollup_export.lock",
        ".last_rollup_export",
        ".last_rollup_export_fail",
        unified_rollup.PUBLISHED_RECORD_NAME,
        unified_rollup.PUBLISHED_LOCK_NAME,
    }
)
# The history indexes, SQLite's files beside them, and the copies that
# _quarantine_corrupt_index_db() sets aside, which hold conversation titles too.
_OWNED_INDEX_RE = re.compile(
    r"(history_index|history_index_v3|token-usage-index)\.sqlite3(-journal|(-wal|-shm)?(\.corrupt\.[0-9]+)?)"
)
_OWNED_STATE_SUBDIRS = frozenset({"update", "telemetry", "reports"})


# ---------------------------------------------------------------------------
# Launcher script template (unified across all three variants)
# ---------------------------------------------------------------------------

_LAUNCHER_TEMPLATE = r'''#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# token-usage-ctl managed launcher v1
"""Dynamic launcher for token-usage admin CLI with explicit standalone cleanup."""

from __future__ import annotations

import sys

# Strip script directory from sys.path before stdlib imports to prevent shadowing (e.g. json.py).
if sys.path and sys.path[0]:
    sys.path.pop(0)

import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_HARNESS: str = __DEFAULT_HARNESS__
HINT_ADMIN_SCRIPTS: List[str] = __HINT_SCRIPTS__
HARNESS_ORDER: Tuple[str, ...] = ("agy", "claude", "codex")
CLAUDE_MCP_PREFIX = "mcp__plugin_token-usage_token-usage-mcp__"
CODEX_STATUSLINE_TOOL = "token_usage_statusline"

_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_LINK_REPARSE_TAGS = frozenset({_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT})


def _resolve_home() -> Path:
    for key in ("HOME", "USERPROFILE"):
        val = os.environ.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())
    return Path.home()


HOME = _resolve_home()


def _env_flag(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return raw in ("1", "true", "yes", "on", "y")


def _is_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag and tag in _LINK_REPARSE_TAGS)


def _is_safe_script(path: Path) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if _is_link(st) or not stat.S_ISREG(st.st_mode):
        return False
    if hasattr(os, "getuid"):
        if st.st_uid not in (os.getuid(), 0):
            return False
        if (st.st_mode & 0o002) != 0:
            return False
    return True


def _semver_key(path: Path) -> Tuple[int, Tuple[int, ...], int, str]:
    text = path.name.strip().lstrip("vV").split("+", 1)[0]
    pre = 0 if "-" in text else 1
    parts = text.split("-", 1)[0].split(".")
    if parts and all(p.isascii() and p.isdigit() for p in parts):
        return (1, tuple(int(p) for p in parts), pre, path.name)
    return (0, (), pre, path.name)


def _find_installed_admins_by_harness() -> Dict[str, List[Path]]:
    by_harness: Dict[str, List[Path]] = {h: [] for h in HARNESS_ORDER}
    seen = set()

    def _add(harness: str, p: Path) -> None:
        if not _is_safe_script(p):
            return
        try:
            key = os.path.normcase(os.path.realpath(str(p)))
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            by_harness[harness].append(p)

    # 1. Standard unversioned / semver-sorted plugin install locations FIRST.
    _add("agy", HOME / ".gemini" / "config" / "plugins" / "token-usage" / "scripts" / "token_usage_admin.py")

    claude_base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(HOME / ".claude"))
    claude_cache = claude_base / "plugins" / "cache" / "teds-token-usage" / "token-usage"
    if claude_cache.is_dir():
        try:
            children = sorted((c for c in claude_cache.iterdir() if c.is_dir()), key=_semver_key, reverse=True)
            for child in children:
                _add("claude", child / "scripts" / "token_usage_admin.py")
        except OSError:
            pass
    claude_local_mp = claude_base / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases"
    if claude_local_mp.is_dir():
        try:
            children = sorted((c for c in claude_local_mp.iterdir() if c.is_dir()), key=_semver_key, reverse=True)
            for child in children:
                _add("claude", child / "scripts" / "token_usage_admin.py")
        except OSError:
            pass

    codex_base = Path(os.environ.get("CODEX_HOME") or str(HOME / ".codex"))
    codex_cache = codex_base / "plugins" / "cache" / "teds-token-usage" / "token-usage"
    if codex_cache.is_dir():
        try:
            children = sorted((c for c in codex_cache.iterdir() if c.is_dir()), key=_semver_key, reverse=True)
            for child in children:
                _add("codex", child / "scripts" / "token_usage_admin.py")
        except OSError:
            pass
    codex_local_mp = codex_base / "plugins" / "local-marketplaces" / "teds-token-usage"
    if codex_local_mp.is_dir():
        _add("codex", codex_local_mp / "scripts" / "token_usage_admin.py")

    # 2. Fallback hint paths for the installing harness (e.g. dev/custom install).
    if DEFAULT_HARNESS in by_harness:
        for raw in HINT_ADMIN_SCRIPTS:
            _add(DEFAULT_HARNESS, Path(raw))

    return by_harness


def _atomic_write_text(path: Path, text: str) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if _is_link(st) or not stat.S_ISREG(st.st_mode):
        return False
    mode = st.st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, mode)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.path.lexists(str(path)) and _is_link(os.lstat(str(path))):
            raise OSError(f"Refusing to replace symlink: {path}")
        os.replace(tmp_name, path)
        return True
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return False


def _read_statusline_meta(prefs_paths: List[Path]) -> Tuple[Any, Optional[str]]:
    for p in prefs_paths:
        try:
            st = os.lstat(str(p))
            if _is_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and ("_previous_statusline" in data or "_statusline_command" in data):
                saved_cmd = data.get("_statusline_command")
                return data.get("_previous_statusline"), saved_cmd if isinstance(saved_cmd, str) else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    return None, None


def _read_prev_statusline(prefs_paths: List[Path]) -> Any:
    prev, _ = _read_statusline_meta(prefs_paths)
    return prev


_CTL_STATUSLINE_PATH_RE = re.compile(
    r"(?:^|/)(?:teds-token-usage/(?:releases/[^/]+|token-usage/[^/]+)|(?:claude|agy|codex)-token-usage-[^/]+|token-usage)/scripts/statusline\.py$"
)
_CTL_SHELL_META_RE = re.compile(r"[|;&\n\r`<>]|\$\(")
_CTL_PYTHON_BIN_RE = re.compile(r"^python(?:3(?:\.\d+)?)?(?:\.exe)?$", re.IGNORECASE)


def _is_owned_statusline_command(command: Any, saved_command: Optional[str] = None) -> bool:
    import shlex

    if not isinstance(command, str) or not command.strip():
        return False
    stripped = command.strip()
    if isinstance(saved_command, str) and saved_command.strip() and stripped == saved_command.strip():
        return True
    if _CTL_SHELL_META_RE.search(stripped):
        return False
    try:
        tokens = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError:
        return False
    if len(tokens) != 2:
        return False
    exe_base = os.path.basename(tokens[0].replace("\\", "/"))
    if not _CTL_PYTHON_BIN_RE.fullmatch(exe_base):
        return False
    target = tokens[1].strip('"').strip("'")
    norm_target = os.path.normcase(os.path.normpath(target)).replace("\\", "/")
    return bool(_CTL_STATUSLINE_PATH_RE.search(norm_target))


def _cleanup_json_settings(
    settings_path: Path,
    *,
    remove_claude_allow: bool = False,
    prev_statusline: Any = None,
    saved_command: Optional[str] = None,
) -> bool:
    try:
        st = os.lstat(str(settings_path))
        if _is_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > 4 * 1024 * 1024:
            return False
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    changed = False
    sl = data.get("statusLine")
    if isinstance(sl, dict) and _is_owned_statusline_command(sl.get("command"), saved_command=saved_command):
        if isinstance(prev_statusline, dict) and prev_statusline:
            data["statusLine"] = prev_statusline
        else:
            data.pop("statusLine", None)
        changed = True
    if remove_claude_allow and isinstance(data.get("permissions"), dict):
        allow = data["permissions"].get("allow")
        if isinstance(allow, list):
            new_allow = [r for r in allow if not (isinstance(r, str) and r.startswith(CLAUDE_MCP_PREFIX))]
            if len(new_allow) != len(allow):
                data["permissions"]["allow"] = new_allow
                changed = True
    if changed:
        return _atomic_write_text(settings_path, json.dumps(data, indent=2) + "\n")
    return False


_TABLE_HEADER_RE = re.compile(r"^\s*\[\[?\s*[^\]]+\]\]?\s*(?:#.*)?$")
_TUI_HEADER_RE = re.compile(r"^\s*\[\s*tui\s*\]\s*(?:#.*)?$")
_PROVIDER_KEY_RE = re.compile(r"^(?P<indent>\s*)status_line_provider\s*=\s*(?P<value>.*?)\s*$")


def _scan_toml_line(line: str, depth: int, ml_quote: Optional[str]) -> Tuple[int, Optional[str]]:
    i, n = 0, len(line)
    while i < n:
        if ml_quote is not None:
            if ml_quote == '"""' and line[i] == "\\":
                i += 2
                continue
            if line[i : i + 3] == ml_quote:
                ml_quote = None
                i += 3
                continue
            i += 1
            continue
        ch = line[i]
        if ch == "#":
            break
        if line[i : i + 3] in ('"""', "'" * 3):
            ml_quote = line[i : i + 3]
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            i += 1
            while i < n and line[i] != "'":
                i += 1
            i += 1
            continue
        if ch in ("[", "{"):
            depth += 1
        elif ch in ("]", "}") and depth > 0:
            depth -= 1
        i += 1
    return depth, ml_quote


def _cleanup_codex_toml(config_path: Path, prev_statusline: Any = None) -> bool:
    try:
        st = os.lstat(str(config_path))
        if _is_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > 4 * 1024 * 1024:
            return False
        text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = text.splitlines()
    in_tui = False
    depth = 0
    ml_quote: Optional[str] = None
    target_idx: Optional[int] = None
    target_indent = ""
    for idx, line in enumerate(lines):
        if depth == 0 and ml_quote is None:
            if _TABLE_HEADER_RE.match(line):
                in_tui = bool(_TUI_HEADER_RE.match(line))
                continue
            if in_tui:
                m = _PROVIDER_KEY_RE.match(line)
                if m and re.search(r'tool\s*=\s*["\']' + re.escape(CODEX_STATUSLINE_TOOL) + r'["\']', m.group("value")):
                    target_idx = idx
                    target_indent = m.group("indent")
                    depth, ml_quote = _scan_toml_line(line, depth, ml_quote)
                    break
        depth, ml_quote = _scan_toml_line(line, depth, ml_quote)
    if target_idx is None:
        return False
    if depth != 0 or ml_quote is not None:
        return False  # The value continues on later lines, which a one-line edit would orphan.
    prev = prev_statusline.strip().replace("\t", " ") if isinstance(prev_statusline, str) else ""
    if prev and prev.isprintable():
        lines[target_idx] = f"{target_indent}status_line_provider = {prev}"
    else:
        del lines[target_idx]
    return _atomic_write_text(config_path, "\n".join(lines) + "\n")


def _safe_rollup_dir() -> Optional[Path]:
    explicit = os.environ.get("TOKEN_USAGE_ROLLUP_DIR", "").strip()
    if explicit:
        if any(ord(c) < 32 or ord(c) == 127 for c in explicit):
            return None
        if len(explicit) >= 2 and explicit[0] in ("\\", "/") and explicit[1] in ("\\", "/"):
            return None
        if explicit == "~":
            expanded = str(HOME)
        elif explicit.startswith("~/") or explicit.startswith("~\\"):
            rest = explicit[2:]
            if rest.startswith(("/", "\\")):
                return None
            expanded = os.path.join(str(HOME), rest)
        elif explicit.startswith("~"):
            return None
        else:
            expanded = explicit
        if not os.path.isabs(expanded):
            return None
        norm = os.path.abspath(expanded)
        forbidden = {"/", "/tmp", "/private/tmp", os.path.abspath(str(HOME))}
        if norm == os.path.dirname(norm) or os.path.normcase(norm) in {os.path.normcase(f) for f in forbidden}:
            return None
        return Path(norm)
    if sys.platform == "darwin":
        return HOME / "Library" / "Application Support" / "token-usage" / "rollups"
    if os.name == "nt":
        la = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(la) if (la and os.path.isabs(la)) else HOME / "AppData" / "Local"
        return base / "token-usage" / "rollups"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if (xdg and os.path.isabs(xdg) and not xdg.startswith("//")) else HOME / ".local" / "share"
    return base / "token-usage" / "rollups"


def _is_private_dir(path: Path) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if _is_link(st) or not stat.S_ISDIR(st.st_mode):
        return False
    if hasattr(os, "getuid"):
        if st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
            return False
    return True


def _cleanup_rollups() -> int:
    rdir = _safe_rollup_dir()
    if rdir is None or not _is_private_dir(rdir):
        return 0
    removed = 0
    pat = re.compile(r"^(agy|claude|codex)\.[0-9a-f]{16}(\.[0-9]{8}_[0-9]{8})?\.sqlite3$", re.ASCII)
    for sub in (rdir, rdir / "archive"):
        if not _is_private_dir(sub):
            continue
        try:
            entries = list(sub.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not pat.fullmatch(entry.name):
                continue
            try:
                est = os.lstat(str(entry))
                if _is_link(est) or not stat.S_ISREG(est.st_mode):
                    continue
                entry.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _standalone_cleanup(*, yes: bool) -> int:
    if _env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE"):
        print("Error: Cleanup is disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.", file=sys.stderr)
        return 2
    if not yes:
        if not sys.stdin.isatty():
            print("Error: Standalone cleanup requires --yes when stdin is not a TTY.", file=sys.stderr)
            return 2
        try:
            ans = input(
                "No installed token-usage plugin found. Clean leftover configs, rollups, and remove launcher? [y/N]: "
            ).strip().lower()
        except EOFError:
            print("Aborted.")
            return 0
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 0

    print("No installed token-usage plugin found; running standalone post-uninstall cleanup.")
    agy_prev = _read_prev_statusline([HOME / ".gemini" / "config" / "token-usage" / "preferences.json"])
    agy_settings = Path(os.environ.get("TOKEN_USAGE_AGY_SETTINGS_FILE") or str(HOME / ".gemini" / "antigravity-cli" / "settings.json"))
    if _cleanup_json_settings(agy_settings, prev_statusline=agy_prev):
        print(f"  Cleaned Antigravity statusLine in {agy_settings}")

    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(HOME / ".claude"))
    claude_prev, claude_saved_cmd = _read_statusline_meta([
        claude_dir / "plugins" / "data" / "token-usage-teds-token-usage" / "preferences.json",
        claude_dir / "plugins" / "data" / "token-usage" / "preferences.json",
    ])
    if _cleanup_json_settings(
        claude_dir / "settings.json",
        remove_claude_allow=True,
        prev_statusline=claude_prev,
        saved_command=claude_saved_cmd,
    ):
        print(f"  Cleaned Claude Code settings in {claude_dir / 'settings.json'}")

    codex_dir = Path(os.environ.get("CODEX_HOME") or str(HOME / ".codex"))
    codex_prev = _read_prev_statusline([codex_dir / "plugins" / "data" / "token-usage" / "preferences.json"])
    if _cleanup_codex_toml(codex_dir / "config.toml", prev_statusline=codex_prev):
        print(f"  Cleaned Codex statusline in {codex_dir / 'config.toml'}")

    # Clean orphaned local-marketplaces/teds-token-usage directories now that host plugins are removed.
    import shutil
    for mp_dir in (
        claude_dir / "plugins" / "local-marketplaces" / "teds-token-usage",
        codex_dir / "plugins" / "local-marketplaces" / "teds-token-usage",
    ):
        if os.path.lexists(str(mp_dir)):
            try:
                mst = os.lstat(str(mp_dir))
                if not _is_link(mst) and stat.S_ISDIR(mst.st_mode) and (not hasattr(os, "getuid") or mst.st_uid == os.getuid()):
                    shutil.rmtree(mp_dir)
                    print(f"  Removed orphaned local marketplace {mp_dir}")
            except OSError as exc:
                print(f"  Note: could not remove orphaned local marketplace {mp_dir}: {exc}", file=sys.stderr)

    removed_rollups = _cleanup_rollups()
    print(f"  Removed {removed_rollups} rollup/archive file(s).")

    self_path = Path(os.path.abspath(__file__))
    cmd_wrapper = self_path.with_suffix(".cmd")
    removed_self = False
    for target in (cmd_wrapper, self_path):
        try:
            if os.path.lexists(str(target)):
                st = os.lstat(str(target))
                if not _is_link(st) and stat.S_ISREG(st.st_mode):
                    target.unlink()
                    if target == self_path:
                        removed_self = True
        except OSError:
            if target == cmd_wrapper:
                print(f"  Note: could not remove running wrapper {cmd_wrapper}; delete it manually.", file=sys.stderr)
    if removed_self:
        print(f"  Removed launcher {self_path}")
    return 0


def _split_launcher_harness_arg(argv: List[str]) -> Tuple[Optional[str], List[str]]:
    if not argv:
        return None, []
    if argv[0] == "--harness":
        if len(argv) < 2 or argv[1] not in HARNESS_ORDER:
            print(f"Error: --harness requires one of {', '.join(HARNESS_ORDER)}.", file=sys.stderr)
            raise SystemExit(2)
        return argv[1], argv[2:]
    if argv[0].startswith("--harness="):
        val = argv[0].split("=", 1)[1]
        if val not in HARNESS_ORDER:
            print(f"Error: --harness requires one of {', '.join(HARNESS_ORDER)}.", file=sys.stderr)
            raise SystemExit(2)
        return val, argv[1:]
    return None, argv


def _delegate(target: Path, forwarded_argv: List[str]) -> int:
    argv = [sys.executable or "python3", "-I", str(target)] + forwarded_argv
    if os.name == "nt":
        return subprocess.call(argv)
    os.execv(argv[0], argv)
    return 0


def main() -> int:
    explicit_harness, rest = _split_launcher_harness_arg(sys.argv[1:])
    by_harness = _find_installed_admins_by_harness()
    installed_harnesses = [h for h in HARNESS_ORDER if by_harness[h]]

    if explicit_harness is not None:
        if not by_harness[explicit_harness]:
            print(f"Error: No installed token-usage plugin found for harness '{explicit_harness}'.", file=sys.stderr)
            return 2
        return _delegate(by_harness[explicit_harness][0], rest)

    if installed_harnesses:
        if not rest and len(installed_harnesses) > 1 and sys.stdin.isatty():
            print("Installed token-usage plugins:")
            for idx, h in enumerate(installed_harnesses, start=1):
                marker = " (default)" if h == DEFAULT_HARNESS else ""
                print(f"  {idx}) {h}{marker}")
            try:
                pick = input(f"Select harness [1-{len(installed_harnesses)}] (Enter for default): ").strip()
            except EOFError:
                return 0
            if pick.isdigit() and 1 <= int(pick) <= len(installed_harnesses):
                chosen = installed_harnesses[int(pick) - 1]
                return _delegate(by_harness[chosen][0], rest)
        chosen = DEFAULT_HARNESS if DEFAULT_HARNESS in installed_harnesses else installed_harnesses[0]
        return _delegate(by_harness[chosen][0], rest)

    # No installed plugin found: never run destructive cleanup on read-only commands or --help.
    if any(tok in ("-h", "--help") for tok in rest):
        print(
            "Usage: token-usage-ctl [--harness agy|claude|codex] <command> [args...]\n"
            "No installed token-usage plugin was found.\n"
            "To run standalone post-uninstall cleanup of leftover configs and rollups:\n"
            "  token-usage-ctl prepare-uninstall --yes"
        )
        return 0
    if rest and rest[0] in ("prepare-uninstall", "--prepare-uninstall", "cleanup"):
        return _standalone_cleanup(yes="--yes" in rest[1:])
    print(
        "No installed token-usage plugin found.\n"
        "Run `token-usage-ctl prepare-uninstall --yes` to clean up leftover configs and rollups.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_profile_opt(raw: str, flag_name: str, base_env: Mapping[str, str]) -> str:
    """Strictly validate --app-data-dir / --plugin-data values."""
    expanded = preferences._expand_abs_path(raw, env=base_env)
    if expanded is None:
        raise ValueError(f"{flag_name} must be a safe absolute path (got {raw!r}).")
    return str(expanded)


def _build_env_with_profile(
    base_env: Optional[Mapping[str, str]],
    app_data_dir: Optional[str],
    plugin_data: Optional[str],
) -> Dict[str, str]:
    environ = dict(base_env if base_env is not None else os.environ)
    if app_data_dir is not None:
        environ["ANTIGRAVITY_APP_DATA_DIR"] = _validate_profile_opt(app_data_dir, "--app-data-dir", environ)
        if plugin_data is None:
            # Clear inherited PLUGIN_DATA so copied commands never mutate a different profile's state dir.
            environ.pop("PLUGIN_DATA", None)
    if plugin_data is not None:
        environ["PLUGIN_DATA"] = _validate_profile_opt(plugin_data, "--plugin-data", environ)
    return environ


def _normalize_argv(argv: Sequence[str]) -> List[str]:
    """Allow --export-rollup / --list-rollups / --delete-rollup as subcommand aliases."""
    aliases = {
        "--export-rollup": "export-rollup",
        "--list-rollups": "list-rollups",
        "--delete-rollup": "delete-rollup",
        "--prepare-uninstall": "prepare-uninstall",
        "--install-cli": "install-cli",
        "--print-rollup-env": "print-rollup-env",
    }
    return [aliases.get(tok, tok) for tok in argv]


def _extract_profile_opts(argv: Sequence[str]) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Extract global --app-data-dir / --plugin-data anywhere before '--' without swallowing subcommands."""
    app_dir: Optional[str] = None
    plugin_data: Optional[str] = None
    rest: List[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            rest.extend(argv[i:])
            break
        if tok in ("--app-data-dir", "--plugin-data"):
            if i + 1 >= len(argv):
                raise ValueError(f"{tok} requires an absolute path argument.")
            nxt = argv[i + 1]
            if nxt.startswith("-") or nxt in _KNOWN_SUBCOMMANDS:
                raise ValueError(f"{tok} requires an absolute path argument (got {nxt!r}).")
            if tok == "--app-data-dir":
                app_dir = nxt
            else:
                plugin_data = nxt
            i += 2
            continue
        if tok.startswith("--app-data-dir="):
            app_dir = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("--plugin-data="):
            plugin_data = tok.split("=", 1)[1]
            i += 1
            continue
        rest.append(tok)
        i += 1
    return app_dir, plugin_data, rest


def _stamp_path(env: Mapping[str, str], name: str = LAST_EXPORT_STAMP_NAME) -> Path:
    return preferences.get_state_dir(env=env) / name


def _recent_stamp(path: Path, now_ts: float, window_s: float) -> bool:
    try:
        st = os.lstat(str(path))
        if unified_rollup._is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
            return False
        delta = now_ts - st.st_mtime
        return 0.0 <= delta < window_s
    except OSError:
        return False


def _recent_background_export(env: Mapping[str, str], now_ts: Optional[float] = None) -> bool:
    now_val = time.time() if now_ts is None else now_ts
    return _recent_stamp(_stamp_path(env, LAST_EXPORT_STAMP_NAME), now_val, BACKGROUND_DEBOUNCE_SECONDS) or (
        _recent_stamp(_stamp_path(env, LAST_EXPORT_FAIL_STAMP_NAME), now_val, BACKGROUND_DEBOUNCE_SECONDS)
    )


def _touch_export_stamp(env: Mapping[str, str], name: str = LAST_EXPORT_STAMP_NAME) -> None:
    stamp = _stamp_path(env, name)
    try:
        existed = stamp.parent.exists()
        stamp.parent.mkdir(parents=True, exist_ok=True)
        if not existed or preferences._is_own_state_dir(stamp.parent, env):
            try:
                os.chmod(stamp.parent, 0o700)
            except OSError:
                pass
        if os.path.lexists(str(stamp)) and unified_rollup._is_reparse_or_symlink(os.lstat(str(stamp))):
            return
        fd = os.open(
            str(stamp),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            os.write(fd, f"{time.time():.3f}\n".encode("ascii"))
        finally:
            os.close(fd)
    except OSError:
        pass


@contextlib.contextmanager
def _try_export_lock(env: Mapping[str, str], *, blocking: bool) -> Iterator[bool]:
    """Serialize background debounce check + export + stamp update via .rollup_export.lock."""
    state_dir = preferences.get_state_dir(env=env)
    existed = state_dir.exists()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        if not existed:
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass
        lock_path = state_dir / EXPORT_LOCK_NAME
        if os.path.lexists(str(lock_path)):
            lst = os.lstat(str(lock_path))
            if unified_rollup._is_reparse_or_symlink(lst) or not stat.S_ISREG(lst.st_mode):
                yield False
                return
        fd = unified_rollup.open_lock_file(lock_path)
    except OSError:
        yield False
        return

    locked = False
    try:
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        deadline = time.monotonic() + (10.0 if blocking else 0.0)
        delay = 0.02
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                if not blocking or time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(delay + (secrets.randbelow(20) / 1000.0))
                delay = min(delay * 1.5, 0.15)
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"\0")
        yield True
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def _default_launcher_dir(env: Mapping[str, str]) -> Path:
    home = preferences._resolve_home_dir(env=env)
    return home / ".local" / "bin"


def _is_managed_launcher(path: Path) -> bool:
    try:
        st = os.lstat(str(path))
        if unified_rollup._is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
            return False
        head = path.read_text(encoding="utf-8", errors="ignore")[:512]
        return LAUNCHER_MARKER in head
    except OSError:
        return False


def _find_installed_launcher(env: Mapping[str, str], extra_dir: Optional[Path] = None) -> Optional[Path]:
    dirs: List[Path] = []
    if extra_dir is not None:
        dirs.append(extra_dir)
    dirs.append(_default_launcher_dir(env))
    path_env = env.get("PATH", "")
    for part in path_env.split(os.pathsep):
        if part.strip():
            dirs.append(Path(part.strip()))
    seen = set()
    for d in dirs:
        key = os.path.normcase(os.path.abspath(str(d)))
        if key in seen:
            continue
        seen.add(key)
        cand = d / LAUNCHER_NAME
        if _is_managed_launcher(cand):
            return cand
    return None


def _other_harnesses_installed(env: Mapping[str, str]) -> bool:
    """Return True if another harness's token-usage plugin appears installed on this machine."""
    home = preferences._resolve_home_dir(env=env)
    claude_base = Path(env.get("CLAUDE_CONFIG_DIR") or str(home / ".claude"))
    claude_cache = claude_base / "plugins" / "cache" / "teds-token-usage" / "token-usage"
    if claude_cache.is_dir():
        try:
            if any((c / "scripts" / "token_usage_admin.py").is_file() for c in claude_cache.iterdir() if c.is_dir()):
                return True
        except OSError:
            pass
    claude_local_mp = claude_base / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases"
    if claude_local_mp.is_dir():
        try:
            if any((c / "scripts" / "token_usage_admin.py").is_file() for c in claude_local_mp.iterdir() if c.is_dir()):
                return True
        except OSError:
            pass
    codex_base = Path(env.get("CODEX_HOME") or str(home / ".codex"))
    codex_cache = codex_base / "plugins" / "cache" / "teds-token-usage" / "token-usage"
    if codex_cache.is_dir():
        try:
            if any((c / "scripts" / "token_usage_admin.py").is_file() for c in codex_cache.iterdir() if c.is_dir()):
                return True
        except OSError:
            pass
    if (codex_base / "plugins" / "local-marketplaces" / "teds-token-usage" / "scripts" / "token_usage_admin.py").is_file():
        return True
    return False


def _is_forbidden_state_dir(state_dir: Path, env: Mapping[str, str]) -> bool:
    """Reject removing /, $HOME, ~/.gemini, ~/.claude, ~/.codex, /tmp, symlinks, or ancestors of $HOME."""
    if not os.path.lexists(str(state_dir)):
        return False
    try:
        lst = os.lstat(str(state_dir))
    except OSError:
        return True
    if unified_rollup._is_reparse_or_symlink(lst) or not stat.S_ISDIR(lst.st_mode):
        return True
    abs_s = os.path.abspath(str(state_dir))
    real_s = os.path.normcase(os.path.realpath(abs_s))
    if abs_s == os.path.dirname(abs_s) or real_s == os.path.dirname(real_s):
        return True
    home = preferences._resolve_home_dir(env=env)
    home_real = os.path.normcase(os.path.realpath(str(home)))
    forbidden = {
        os.path.normcase(os.path.realpath("/tmp")) if os.path.exists("/tmp") else "/tmp",
        os.path.normcase("/tmp"),
        os.path.normcase("/private/tmp"),
        home_real,
        os.path.normcase(os.path.realpath(str(home / ".gemini"))),
        os.path.normcase(os.path.realpath(str(home / ".claude"))),
        os.path.normcase(os.path.realpath(str(home / ".codex"))),
    }
    if real_s in forbidden:
        return True
    # Reject any ancestor of $HOME.
    if home_real.startswith(real_s.rstrip(os.sep) + os.sep):
        return True
    return False


def _remove_owned_state_dir(
    state_dir: Path,
    env: Mapping[str, str],
    keep: AbstractSet[str] = frozenset(),
) -> Tuple[bool, Optional[str]]:
    """Safely remove only allowlisted plugin files/subdirs inside state_dir, then rmdir if empty."""
    if not os.path.lexists(str(state_dir)):
        return False, None
    if _is_forbidden_state_dir(state_dir, env):
        return False, f"Refusing to remove unsafe or shared directory {state_dir}"

    def _clean_subdir(sub: Path) -> None:
        st = os.lstat(str(sub))
        if unified_rollup._is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
            return
        for item in list(sub.iterdir()):
            ist = os.lstat(str(item))
            if unified_rollup._is_reparse_or_symlink(ist):
                continue
            if stat.S_ISDIR(ist.st_mode):
                _clean_subdir(item)
            elif stat.S_ISREG(ist.st_mode):
                item.unlink()
        try:
            sub.rmdir()
        except OSError:
            pass

    removed_any = False
    try:
        for entry in list(state_dir.iterdir()):
            est = os.lstat(str(entry))
            if unified_rollup._is_reparse_or_symlink(est):
                continue
            if entry.name in keep:
                continue
            owned = entry.name in _OWNED_STATE_FILES or _OWNED_INDEX_RE.fullmatch(entry.name)
            if owned and stat.S_ISREG(est.st_mode):
                entry.unlink()
                removed_any = True
            elif entry.name in _OWNED_STATE_SUBDIRS and stat.S_ISDIR(est.st_mode):
                _clean_subdir(entry)
                removed_any = True
        try:
            state_dir.rmdir()
            return True, None
        except OSError:
            # Non-empty (unrelated user files preserved).
            return removed_any, None
    except OSError as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_enable_unified(args: argparse.Namespace, env: Dict[str, str]) -> int:
    print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)
    updates: Dict[str, Any] = {"unified_rollup": True}
    if getattr(args, "label", None) is not None:
        updates["profile_label"] = args.label
    try:
        token_usage.check_restricted_settings(updates, env=env)
        prefs = preferences.save_security_settings(updates, env=env)
    except (ValueError, PermissionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    exp = history_index.export_rollup(token_usage, env=env, blocking_lock=True)
    if exp.get("status") in ("exported", "unchanged", "verified"):
        _touch_export_stamp(env)
    payload = {"preferences": prefs, "export": exp}
    if getattr(args, "format", "text") == "json":
        print(json.dumps(payload, indent=2))
    else:
        print(f"Unified rollup enabled (rollup_dir: {exp.get('rollup_dir')})")
        if prefs.get("profile_label"):
            print(f"Profile label : {prefs['profile_label']}")
        print(f"Initial export: {exp.get('status')} (rows: {exp.get('rows_written', 0)})")
        if exp.get("warning"):
            print(f"Warning       : {exp['warning']}", file=sys.stderr)
        if exp.get("error"):
            print(f"Export error  : {exp['error']}", file=sys.stderr)
    return 0 if exp.get("status") in ("exported", "unchanged", "verified", "skipped_env_isolation") else 1


def _cmd_disable_unified(args: argparse.Namespace, env: Dict[str, str]) -> int:
    print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)
    try:
        prefs = preferences.save_security_settings({"unified_rollup": False}, env=env)
    except (ValueError, PermissionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    sync = prefs.get("unified_rollup_sync") or {}
    sync_err = sync.get("error")
    if getattr(args, "format", "text") == "json":
        print(json.dumps(prefs, indent=2))
    else:
        print("Unified rollup disabled.")
        if sync.get("removed_active") or sync.get("removed_archives"):
            print(
                f"Removed active={sync.get('removed_active')}, "
                f"archives={sync.get('removed_archives', 0)} in {sync.get('rollup_dir')}"
            )
        if sync_err:
            print(f"Error: Rollup cleanup: {sync_err}", file=sys.stderr)
    return 1 if sync_err else 0


def _cmd_set_label(label: str, fmt: str, env: Dict[str, str]) -> int:
    print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)
    try:
        token_usage.check_restricted_settings({"profile_label": label}, env=env)
        prefs = preferences.save_security_settings({"profile_label": label}, env=env)
    except (ValueError, PermissionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    exp: Optional[Dict[str, Any]] = None
    exp_failed = False
    if prefs.get("unified_rollup"):
        exp = history_index.export_rollup(token_usage, env=env, blocking_lock=True)
        if exp.get("status") in ("exported", "unchanged", "verified"):
            _touch_export_stamp(env)
        elif exp.get("status") not in ("skipped_env_isolation",):
            exp_failed = True
    if fmt == "json":
        print(json.dumps({"preferences": prefs, "export": exp}, indent=2))
    else:
        if prefs.get("profile_label"):
            print(f"Profile label set to: {prefs['profile_label']}")
        else:
            print("Profile label cleared.")
        if exp is not None:
            print(f"Rollup export: {exp.get('status')}")
            if exp.get("warning"):
                print(f"Warning      : {exp['warning']}", file=sys.stderr)
            if exp.get("error"):
                print(f"Export error : {exp['error']}", file=sys.stderr)
    return 1 if exp_failed else 0


def _cmd_set_host(args: argparse.Namespace, env: Dict[str, str]) -> int:
    print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)
    updates: Dict[str, Any] = {}
    clear_keys: List[str] = list(args.clear or [])
    if args.disable_quota is not None:
        try:
            updates["disable_quota"] = preferences.parse_bool_value(args.disable_quota)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    if args.disable_self_update is not None:
        try:
            updates["disable_self_update"] = preferences.parse_bool_value(args.disable_self_update)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    if args.cli_bin is not None:
        updates["cli_bin"] = args.cli_bin
    if args.cli_settings_path is not None:
        updates["cli_settings_path"] = args.cli_settings_path
    if args.model_catalog is not None:
        updates["model_catalog"] = args.model_catalog

    if not updates and not clear_keys:
        hc = preferences.load_host_config(env=env)
        if args.format == "json":
            print(json.dumps(hc, indent=2))
        else:
            print(f"host.json : {hc['path']} (exists={hc['exists']})")
            print(f"overrides : {json.dumps(hc['overrides'])}")
            if hc.get("warning"):
                print(f"warning   : {hc['warning']}")
        return 0

    try:
        hc = preferences.save_host_config(updates, clear_keys=tuple(clear_keys), env=env)
    except (ValueError, PermissionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(hc, indent=2))
    else:
        print(f"Saved host.json to {hc['path']} (mode 0600)")
        print(f"Active overrides: {json.dumps(hc['overrides'])}")
    return 0


def _run_export_with_deadline(env: Dict[str, str], *, blocking_lock: bool, deadline: Optional[float]) -> Dict[str, Any]:
    try:
        return history_index.export_rollup(
            token_usage,
            env=env,
            blocking_lock=blocking_lock,
            deadline=deadline,
        )
    except TypeError:
        return history_index.export_rollup(
            token_usage,
            env=env,
            blocking_lock=blocking_lock,
        )


def _cmd_export_rollup(args: argparse.Namespace, env: Dict[str, str]) -> int:
    background = bool(getattr(args, "background", False))
    budget = getattr(args, "budget", None)
    if budget is not None:
        if not isinstance(budget, (int, float)) or not math.isfinite(float(budget)) or float(budget) <= 0.0:
            print("Error: --budget must be a finite positive number of seconds.", file=sys.stderr)
            return 2

    deadline = (time.monotonic() + float(budget)) if budget is not None else None
    if background:
        with _try_export_lock(env, blocking=False) as acquired:
            if not acquired:
                return 0
            if _recent_background_export(env):
                return 0
            res = _run_export_with_deadline(env, blocking_lock=False, deadline=deadline)
            status = res.get("status")
            if status in ("exported", "unchanged", "verified"):
                _touch_export_stamp(env, LAST_EXPORT_STAMP_NAME)
            elif status not in ("busy", "disabled", "skipped_env_isolation"):
                _touch_export_stamp(env, LAST_EXPORT_FAIL_STAMP_NAME)
        return 0

    print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)
    res = _run_export_with_deadline(env, blocking_lock=True, deadline=deadline)
    status = res.get("status")
    if status in ("exported", "unchanged", "verified"):
        _touch_export_stamp(env, LAST_EXPORT_STAMP_NAME)

    if getattr(args, "format", "text") == "json":
        print(json.dumps(res, indent=2))
    else:
        print(f"Export status : {status}")
        print(f"Rollup dir    : {res.get('rollup_dir') or '(unavailable)'}")
        if res.get("own_source_id"):
            print(f"Source ID     : {res['own_source_id']}")
        if res.get("rows_written"):
            print(f"Rows written  : {res['rows_written']:,}")
        if res.get("warning"):
            print(f"Warning       : {res['warning']}", file=sys.stderr)
        if res.get("error"):
            print(f"Error         : {res['error']}", file=sys.stderr)

    if status in ("exported", "unchanged", "verified"):
        return 0
    if status == "disabled":
        return 2
    return 1


def _cmd_list_rollups(args: argparse.Namespace, env: Dict[str, str]) -> int:
    try:
        token_usage.check_leaderboard_allowed(env=env)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if unified_rollup.is_unified_disabled_by_env(env=env):
        print("Error: Unified rollup is disabled by TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP.", file=sys.stderr)
        return 2

    info = unified_rollup.list_rollups(env=env)
    if getattr(args, "format", "text") == "json":
        print(json.dumps(info, indent=2))
        return 0

    print(f"Rollup directory : {info.get('rollup_dir') or '(unavailable)'}")
    print(f"Archive files    : {info.get('archive_count', 0)}")
    if info.get("dir_error"):
        print(f"Directory error  : {info['dir_error']}")
    if info.get("warning"):
        print(f"Warning          : {info['warning']}")
    sources = info.get("sources") or []
    if not sources:
        print("No active rollup files found.")
        return 0
    for s in sources:
        label = s.get("profile_label") or ""
        lbl_str = f" ({label})" if label else ""
        if s.get("available"):
            tot = s.get("active_totals") or {}
            print(
                f"  {s['harness']}.{s['source_id']}  {s['harness_label']}{lbl_str}  "
                f"tokens={int(tot.get('total_tokens') or 0):,}  "
                f"sessions={int(tot.get('sessions') or 0)}  verified={s.get('verified_at')}"
            )
        else:
            print(f"  {s['harness']}.{s['source_id']}  {s['harness_label']}  status={s.get('reason')}")
    return 0


def _delete_own_rollups(env: Mapping[str, str]) -> Dict[str, Any]:
    return unified_rollup.delete_own_rollups(
        HARNESS, preferences.get_profile_canonical_root(env=env), preferences.get_state_dir(env=env), env=env
    )


def _cmd_delete_rollup(args: argparse.Namespace, env: Dict[str, str]) -> int:
    if preferences.env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=env):
        print("Error: Writes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.", file=sys.stderr)
        return 2
    if preferences.env_flag("TOKEN_USAGE_CURRENT_SESSION_ONLY", env=env):
        print("Error: Rollup deletion is disabled by TOKEN_USAGE_CURRENT_SESSION_ONLY.", file=sys.stderr)
        return 2

    if unified_rollup.delete_blocked_by_isolation_env(env=env):
        print(
            "Error: Refusing to delete the real rollup while TOKEN_USAGE_PREFS_FILE or TOKEN_USAGE_INDEX_DB "
            "is set without TOKEN_USAGE_ROLLUP_DIR.",
            file=sys.stderr,
        )
        return 2

    harness = getattr(args, "harness", None) or HARNESS
    try:
        unified_rollup.validate_harness(harness)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    source_id = getattr(args, "source_id", None)
    if source_id is not None:
        try:
            unified_rollup.validate_source_id(source_id)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    else:
        if harness != HARNESS:
            print("Error: Specify SOURCE_ID when deleting another harness's rollup.", file=sys.stderr)
            return 2
        print(f"Target state directory: {preferences.get_state_dir(env=env)}", file=sys.stderr)

    if source_id is None:
        res = _delete_own_rollups(env)
        target = ", ".join(f"{harness}.{sid}" for sid in res["source_ids"])
    else:
        target = f"{harness}.{source_id}"
        print(f"Target rollup: {target}", file=sys.stderr)
        res = unified_rollup.delete_rollup(harness, source_id, env=env)
        if harness == HARNESS and not res.get("error"):
            unified_rollup.forget_published(
                harness,
                source_id,
                preferences.get_profile_canonical_root(env=env),
                preferences.get_state_dir(env=env),
                env=env,
            )
    if getattr(args, "format", "text") == "json":
        print(json.dumps(res, indent=2))
    elif res.get("error"):
        print(f"Error: {res['error']}", file=sys.stderr)
    elif not res["deleted"] and source_id is None:
        print("No rollup found for the current profile.")
    else:
        print(
            f"Deleted rollup {target}: active={res['removed_active']}, "
            f"archives={res['removed_archives']} (dir: {res.get('rollup_dir')})"
        )
    if source_id is None and preferences.load_preferences(env=env).get("unified_rollup"):
        print(
            "Note: Unified rollup is still enabled, so the next export publishes it again. "
            "Run disable-unified to stop that.",
            file=sys.stderr,
        )
    return 0 if not res.get("error") else 1


def _cmd_print_rollup_env(args: argparse.Namespace, env: Dict[str, str]) -> int:
    info = unified_rollup.resolve_rollup_dir_info(env=env)
    rdir = info["path"]
    if rdir is None:
        print("Error: Could not resolve rollup directory.", file=sys.stderr)
        return 2
    rdir_str = str(rdir)
    shell = getattr(args, "shell", "auto")
    if shell == "auto":
        if os.name == "nt":
            shell = "powershell"
        elif sys.platform == "darwin":
            shell = "launchd"
        else:
            shell = "systemd"
    if shell == "systemd":
        escaped = rdir_str.replace("\\", "\\\\").replace('"', '\\"')
        print("# Save to ~/.config/environment.d/90-token-usage.conf (then log out/in or restart GUI apps):")
        print(f'TOKEN_USAGE_ROLLUP_DIR="{escaped}"')
    elif shell == "launchd":
        print("# Apply to macOS GUI apps (add to a LaunchAgent to persist across reboots):")
        print(f"launchctl setenv TOKEN_USAGE_ROLLUP_DIR {shlex.quote(rdir_str)}")
    elif shell == "powershell":
        escaped_ps = rdir_str.replace("'", "''")
        print("# Persist for current user in PowerShell (restart GUI apps afterward):")
        print(f"[Environment]::SetEnvironmentVariable('TOKEN_USAGE_ROLLUP_DIR', '{escaped_ps}', 'User')")
    elif shell == "cmd":
        escaped_cmd = rdir_str.replace('"', '\\"')
        print(f'setx TOKEN_USAGE_ROLLUP_DIR "{escaped_cmd}"')
    elif shell == "fish":
        print(f"set -Ux TOKEN_USAGE_ROLLUP_DIR {shlex.quote(rdir_str)}")
    else:
        print(f"export TOKEN_USAGE_ROLLUP_DIR={shlex.quote(rdir_str)}")
    return 0


def _cmd_install_cli(args: argparse.Namespace, env: Dict[str, str]) -> int:
    if preferences.env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=env):
        print("Error: Launcher changes are disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.", file=sys.stderr)
        return 2

    target_dir = Path(args.dir).expanduser() if getattr(args, "dir", None) else _default_launcher_dir(env)
    target_path = target_dir / LAUNCHER_NAME
    cmd_wrapper = target_dir / f"{LAUNCHER_NAME}.cmd"

    if getattr(args, "remove", False):
        if os.path.lexists(str(target_path)):
            if not _is_managed_launcher(target_path):
                print(
                    f"Error: Refusing to remove unmanaged or symlinked file at {target_path}",
                    file=sys.stderr,
                )
                return 2
        removed = False
        if os.path.lexists(str(target_path)):
            target_path.unlink()
            removed = True
        if os.path.lexists(str(cmd_wrapper)):
            cst = os.lstat(str(cmd_wrapper))
            if not unified_rollup._is_reparse_or_symlink(cst) and stat.S_ISREG(cst.st_mode):
                cmd_wrapper.unlink()
                removed = True
        if getattr(args, "format", "text") == "json":
            print(json.dumps({"removed": removed, "path": str(target_path)}, indent=2))
        else:
            print(f"Removed {target_path}" if removed else f"{target_path} was not installed.")
        return 0

    for check_p in (target_path, cmd_wrapper):
        if os.path.lexists(str(check_p)):
            st = os.lstat(str(check_p))
            if unified_rollup._is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
                print(f"Error: Refusing to overwrite symlink or non-regular file at {check_p}", file=sys.stderr)
                return 2
    if os.path.lexists(str(target_path)) and not _is_managed_launcher(target_path):
        print(
            f"Error: Refusing to overwrite unmanaged file at {target_path} (missing {LAUNCHER_MARKER!r}).",
            file=sys.stderr,
        )
        return 2

    target_dir.mkdir(parents=True, exist_ok=True)
    hint_list = [os.path.abspath(__file__)]
    content = _LAUNCHER_TEMPLATE.replace("__DEFAULT_HARNESS__", json.dumps(HARNESS)).replace(
        "__HINT_SCRIPTS__", json.dumps(hint_list)
    )

    fd, tmp_name = tempfile.mkstemp(prefix=f".{LAUNCHER_NAME}.", suffix=".tmp", dir=str(target_dir))
    try:
        try:
            os.fchmod(fd, 0o755)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    if os.name == "nt":
        w_fd, w_tmp = tempfile.mkstemp(prefix=f".{LAUNCHER_NAME}.cmd.", suffix=".tmp", dir=str(target_dir))
        try:
            with os.fdopen(w_fd, "w", encoding="utf-8") as fh:
                fh.write(f'@echo off\r\npython -I "%~dp0{LAUNCHER_NAME}" %*\r\n')
            os.replace(w_tmp, cmd_wrapper)
        except Exception:
            try:
                os.unlink(w_tmp)
            except OSError:
                pass
            raise

    path_parts = [os.path.normcase(os.path.abspath(p)) for p in env.get("PATH", "").split(os.pathsep) if p.strip()]
    in_path = os.path.normcase(os.path.abspath(str(target_dir))) in path_parts

    if getattr(args, "format", "text") == "json":
        print(json.dumps({"installed": True, "path": str(target_path), "in_path": in_path}, indent=2))
    else:
        print(f"Installed {LAUNCHER_NAME} at {target_path}")
        if not in_path:
            print(f"Note: {target_dir} is not currently in your PATH. Add `export PATH=\"{target_dir}:$PATH\"` to your shell rc.")
    return 0


def _build_uninstall_command(env: Mapping[str, str]) -> str:
    iso_root = preferences.get_isolated_profile_root(env=env)
    if iso_root is not None:
        if os.name == "nt":
            return f'set "ANTIGRAVITY_APP_DATA_DIR={iso_root}" && agy plugin uninstall token-usage'
        return f"ANTIGRAVITY_APP_DATA_DIR={shlex.quote(str(iso_root))} agy plugin uninstall token-usage"
    return "agy plugin uninstall token-usage"


def _cmd_prepare_uninstall(args: argparse.Namespace, env: Dict[str, str]) -> int:
    if preferences.env_flag("TOKEN_USAGE_DISABLE_PREFS_WRITE", env=env):
        print("Error: prepare-uninstall is disabled by TOKEN_USAGE_DISABLE_PREFS_WRITE.", file=sys.stderr)
        return 2

    state_dir = preferences.get_state_dir(env=env)
    print(f"Target state directory: {state_dir}", file=sys.stderr)
    yes = bool(getattr(args, "yes", False))
    remove_state = bool(getattr(args, "remove_state", False))

    if not yes:
        if not sys.stdin.isatty():
            print("Error: prepare-uninstall requires --yes when stdin is not a TTY.", file=sys.stderr)
            return 2
        try:
            ans = input("Disable statusLine, hooks, and unified rollup, and remove rollup files? [y/N]: ").strip().lower()
        except EOFError:
            print("Aborted.")
            return 0
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 0

    summary: Dict[str, Any] = {
        "state_dir": str(state_dir),
        "statusline_disabled": False,
        "hooks_disabled": False,
        "unified_disabled": False,
        "launcher_removed": False,
        "state_dir_removed": False,
        "uninstall_command": _build_uninstall_command(env),
        "warnings": [],
        "errors": [],
    }

    # 1. Disable statusLine and hooks.json (fall back to direct host cleanup if preferences.json is corrupt).
    try:
        res_prefs = preferences.save_preferences(
            {"agy_statusline": False, "precision_speed_hooks": False},
            env=env,
        )
        sl_sync = res_prefs.get("statusline_sync") or {}
        hk_sync = res_prefs.get("hooks_sync") or {}
        summary["statusline_disabled"] = bool(sl_sync.get("synced"))
        summary["hooks_disabled"] = bool(hk_sync.get("synced"))
        if sl_sync.get("error"):
            # An isolated profile leaves shared settings alone; that is not a failure.
            summary["warnings" if sl_sync.get("skipped") else "errors"].append(f"statusline: {sl_sync['error']}")
        if hk_sync.get("error"):
            # An isolated profile leaves shared settings alone; that is not a failure.
            summary["warnings" if hk_sync.get("skipped") else "errors"].append(f"hooks: {hk_sync['error']}")
    except ValueError as exc:
        summary["warnings"].append(f"preferences.json left untouched ({exc}); running direct host cleanup.")
        sl_sync = preferences.sync_agy_statusline(False, env=env)
        hk_sync = preferences.sync_hooks_json(False, env=env)
        summary["statusline_disabled"] = bool(sl_sync.get("synced"))
        summary["hooks_disabled"] = bool(hk_sync.get("synced"))
        if sl_sync.get("error"):
            # An isolated profile leaves shared settings alone; that is not a failure.
            summary["warnings" if sl_sync.get("skipped") else "errors"].append(f"statusline: {sl_sync['error']}")
        if hk_sync.get("error"):
            # An isolated profile leaves shared settings alone; that is not a failure.
            summary["warnings" if hk_sync.get("skipped") else "errors"].append(f"hooks: {hk_sync['error']}")
    except (PermissionError, OSError) as exc:
        summary["errors"].append(f"preferences: {exc}")

    # 2. Disable unified rollup and remove rollup files (fall back to direct rollup delete if prefs corrupt).
    try:
        res_sec = preferences.save_security_settings({"unified_rollup": False}, env=env)
        summary["unified_disabled"] = not res_sec.get("unified_rollup")
        rollup_sync = res_sec.get("unified_rollup_sync") or {}
        summary["rollup_cleanup"] = rollup_sync
        if rollup_sync.get("error"):
            summary["errors"].append(f"rollup_cleanup: {rollup_sync['error']}")
    except ValueError as exc:
        if not summary["warnings"]:
            summary["warnings"].append(f"preferences.json left untouched ({exc}); running direct rollup cleanup.")
        summary["unified_disabled"] = True
        if not unified_rollup.delete_blocked_by_isolation_env(env=env):
            del_res = _delete_own_rollups(env)
            summary["rollup_cleanup"] = del_res
            if del_res.get("error"):
                summary["errors"].append(f"rollup_cleanup: {del_res['error']}")
    except (PermissionError, OSError) as exc:
        summary["errors"].append(f"security: {exc}")

    # 3. Remove optional token-usage-ctl launcher only when no other harness plugin remains installed.
    launcher = _find_installed_launcher(env)
    if launcher is not None and not _other_harnesses_installed(env):
        try:
            launcher.unlink()
            cmd_w = launcher.with_suffix(".cmd")
            if os.path.lexists(str(cmd_w)):
                cst = os.lstat(str(cmd_w))
                if not unified_rollup._is_reparse_or_symlink(cst) and stat.S_ISREG(cst.st_mode):
                    cmd_w.unlink()
            summary["launcher_removed"] = True
        except OSError as exc:
            summary["errors"].append(f"launcher: {exc}")

    if not remove_state and not yes and sys.stdin.isatty() and state_dir.is_dir():
        try:
            ans2 = input(f"Also remove plugin state files in {state_dir}? [y/N]: ").strip().lower()
        except EOFError:
            ans2 = "n"
        if ans2 in ("y", "yes"):
            remove_state = True

    if remove_state:
        # The record is the only way to find rollups that could not be deleted.
        rollups_left = bool((summary.get("rollup_cleanup") or {}).get("error"))
        removed_state, state_err = _remove_owned_state_dir(
            state_dir, env, keep={unified_rollup.PUBLISHED_RECORD_NAME} if rollups_left else frozenset()
        )
        summary["state_dir_removed"] = removed_state
        if state_err:
            summary["errors"].append(f"state_dir: {state_err}")
        # Also remove confirmed legacy direct-CLI update state dir when default profile matches.
        legacy_update = preferences._resolve_home_dir(env=env) / ".gemini" / "config" / "token-usage-update"
        if (
            os.path.lexists(str(legacy_update))
            and not _is_forbidden_state_dir(legacy_update, env)
            and not (env.get("TOKEN_USAGE_UPDATE_STATE_DIR") or "").strip()
        ):
            leg_removed, leg_err = _remove_owned_state_dir(legacy_update, env)
            summary["legacy_update_dir_removed"] = leg_removed
            if leg_err:
                summary["errors"].append(f"legacy_update_dir: {leg_err}")

    if getattr(args, "format", "text") == "json":
        print(json.dumps(summary, indent=2))
    else:
        if summary["errors"]:
            print("Prepared token-usage for uninstall with errors:")
        else:
            print("Prepared token-usage for clean uninstall:")
        print(f"  statusLine restored : {summary['statusline_disabled']}")
        print(f"  hooks.json disabled : {summary['hooks_disabled']}")
        print(f"  unified rollup off  : {summary['unified_disabled']}")
        if summary["launcher_removed"]:
            print(f"  removed launcher    : {LAUNCHER_NAME}")
        if summary["state_dir_removed"]:
            print(f"  removed state files : {state_dir}")
        for warn in summary["warnings"]:
            print(f"  warning             : {warn}", file=sys.stderr)
        for err in summary["errors"]:
            print(f"  error               : {err}", file=sys.stderr)
        print(f"\nNext step: run `{summary['uninstall_command']}`")
    return 0 if not summary["errors"] else 1


# ---------------------------------------------------------------------------
# Interactive terminal wizard (zero-arg invocation)
# ---------------------------------------------------------------------------


def _pause_wizard_on_error() -> bool:
    """Flush output and pause on interactive TTYs so errors don't scroll off-screen."""
    sys.stdout.flush()
    sys.stderr.flush()
    if not sys.stdin.isatty():
        return True
    try:
        input("Press Enter to continue...")
    except EOFError:
        return False
    return True


def _print_host_config_state(
    hc: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    heading: str,
) -> None:
    """Print host.json location, existence, all supported keys, and any warning."""
    path = hc.get("path") or str(preferences.get_host_config_path(env=env))
    status = "exists" if hc.get("exists") else "not created"
    overrides = hc.get("overrides") if isinstance(hc.get("overrides"), Mapping) else {}
    keys = sorted(preferences.HOST_CONFIG_KEYS)
    width = max(len(k) for k in keys)
    print(f"{heading} ({path}, {status})")
    for k in keys:
        if k in overrides:
            val_str = json.dumps(overrides[k]) if isinstance(overrides[k], bool) else str(overrides[k])
        else:
            val_str = "(unset)"
        print(f"  {k:<{width}} : {val_str}")
    if hc.get("warning"):
        print(f"  {'warning':<{width}} : {hc['warning']}")


def _run_wizard(env: Dict[str, str]) -> int:
    last_error: Optional[str] = None
    while True:
        prefs = preferences.load_preferences(env=env)
        hc = prefs.get("host_config") or {}
        launcher = _find_installed_launcher(env)
        print("\n=== token-usage Admin Wizard (Antigravity) ===")
        print(f"Profile state dir : {prefs['state_dir']} (default_profile={prefs['is_default_profile']})")
        print(f"Rollup dir        : {prefs.get('rollup_dir') or '(unavailable)'}")
        print(
            f"Unified rollup    : {'ON' if prefs['unified_rollup'] else 'OFF'}"
            + (f"  label={prefs['profile_label']!r}" if prefs.get("profile_label") else "")
        )
        print(
            f"Status line       : {'ON' if prefs['agy_statusline'] else 'OFF'}  "
            f"| Speed hooks: {'ON' if prefs['precision_speed_hooks'] else 'OFF'}  "
            f"| Sidebar: {'ON' if prefs['show_sidebar_entrypoint'] else 'OFF'}"
        )
        print(f"Prompt excerpts   : {'ON' if (prefs.get('prompt_excerpt_policy') or {}).get('enabled') else 'OFF'}")
        hc_path = hc.get("path") or str(preferences.get_host_config_path(env=env))
        hc_overrides = hc.get("overrides") if isinstance(hc.get("overrides"), Mapping) else {}
        hc_status = "exists" if hc.get("exists") else "not created"
        print(f"host.json         : {hc_path} ({hc_status})")
        if hc_overrides:
            for k in sorted(hc_overrides.keys()):
                v = json.dumps(hc_overrides[k]) if isinstance(hc_overrides[k], bool) else str(hc_overrides[k])
                print(f"  {k:<19}: {v}")
        else:
            print("  (no overrides)")
        if hc.get("warning"):
            print(f"  [WARN: {hc['warning']}]")
        print(f"PATH launcher     : {launcher or 'not installed'}")
        if prefs.get("prefs_warning"):
            print(f"WARNING           : {prefs['prefs_warning']}")
        print("\nActions:")
        print("  1) Toggle Unified Rollup (shares 15-min UTC timing, tokens & USD cost across opted-in profiles)")
        print("  2) Set / clear Profile Label")
        print("  3) Toggle Status Line / Speed Hooks / Prompt Excerpts")
        print("  4) Configure Per-Profile Host Overrides (host.json)")
        print("  5) Install / remove optional `token-usage-ctl` launcher on PATH")
        print("  6) Prepare for clean uninstall")
        print("  0) Exit")
        if last_error:
            print(f"\nLast error: {last_error}")
            last_error = None

        try:
            choice = input("Select action [0-6]: ").strip()
        except EOFError:
            return 0

        if choice in ("0", "q", "quit", "exit", ""):
            return 0
        if choice == "1":
            ns = argparse.Namespace(label=None, format="text")
            rc = _cmd_disable_unified(ns, env) if prefs["unified_rollup"] else _cmd_enable_unified(ns, env)
            if rc != 0:
                last_error = "Unified rollup update failed (see error above)."
                if not _pause_wizard_on_error():
                    return 0
        elif choice == "2":
            try:
                raw_label = input("Profile label (1-32 ASCII chars, empty to clear): ")
            except EOFError:
                return 0
            if _cmd_set_label(raw_label, "text", env) != 0:
                last_error = "Profile label update failed (see error above)."
                if not _pause_wizard_on_error():
                    return 0
        elif choice == "3":
            print("  a) Toggle agy status line")
            print("  b) Toggle precision speed hooks")
            print("  c) Toggle sidebar entrypoint")
            print("  d) Disable prompt excerpts")
            try:
                sub = input("Choose [a-d]: ").strip().lower()
            except EOFError:
                return 0
            if sub not in ("a", "b", "c", "d"):
                print("Cancelled." if not sub else "Unknown selection.")
                continue
            try:
                if sub == "a":
                    preferences.save_preferences({"agy_statusline": not prefs["agy_statusline"]}, env=env)
                elif sub == "b":
                    preferences.save_preferences({"precision_speed_hooks": not prefs["precision_speed_hooks"]}, env=env)
                elif sub == "c":
                    preferences.save_preferences({"show_sidebar_entrypoint": not prefs["show_sidebar_entrypoint"]}, env=env)
                elif sub == "d":
                    preferences.save_security_settings({"prompt_excerpt_policy": {"enabled": False}}, env=env)
                print("Updated.")
            except (ValueError, PermissionError, OSError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                last_error = str(exc)
                if not _pause_wizard_on_error():
                    return 0
        elif choice == "4":
            _print_host_config_state(hc, env, heading="Current host.json")
            try:
                key = input("Key to set (or 'clear <key>', blank to cancel): ").strip()
            except EOFError:
                return 0
            if not key:
                continue
            try:
                if key.startswith("clear "):
                    clear_key = key[6:].strip()
                    if clear_key not in preferences.HOST_CONFIG_KEYS:
                        raise ValueError(
                            f"Unknown host.json key {clear_key!r}. "
                            f"Valid keys: {', '.join(sorted(preferences.HOST_CONFIG_KEYS))}."
                        )
                    saved = preferences.save_host_config({}, clear_keys=(clear_key,), env=env)
                    _print_host_config_state(saved, env, heading="Updated host.json")
                else:
                    if key not in preferences.HOST_CONFIG_KEYS:
                        hint = (
                            " Enter only the key name first (e.g. cli_bin); you will be prompted for the value next."
                            if "=" in key
                            else ""
                        )
                        raise ValueError(
                            f"Unknown host.json key {key!r}. "
                            f"Valid keys: {', '.join(sorted(preferences.HOST_CONFIG_KEYS))}.{hint}"
                        )
                    try:
                        val_raw = input(f"Value for {key}: ").strip()
                    except EOFError:
                        return 0
                    val: Any = (
                        preferences.parse_bool_value(val_raw)
                        if key in ("disable_quota", "disable_self_update")
                        else val_raw
                    )
                    saved = preferences.save_host_config({key: val}, env=env)
                    _print_host_config_state(saved, env, heading="Updated host.json")
            except (ValueError, PermissionError, OSError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                last_error = str(exc)
                if not _pause_wizard_on_error():
                    return 0
        elif choice == "5":
            ns = argparse.Namespace(
                dir=str(launcher.parent) if launcher is not None else None,
                remove=bool(launcher),
                format="text",
            )
            if _cmd_install_cli(ns, env) != 0:
                last_error = "Launcher update failed (see error above)."
                if not _pause_wizard_on_error():
                    return 0
        elif choice == "6":
            ns = argparse.Namespace(yes=False, remove_state=False, format="text")
            if _cmd_prepare_uninstall(ns, env) != 0:
                last_error = "Uninstall preparation finished with errors (see above)."
                if not _pause_wizard_on_error():
                    return 0
        else:
            print("Unknown selection.")


# ---------------------------------------------------------------------------
# Argument parser & entry point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="token_usage_admin.py",
        description="Admin CLI and interactive wizard for the Antigravity token-usage plugin.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--app-data-dir",
        default=None,
        help="Target an isolated Antigravity profile root (absolute path; overrides ANTIGRAVITY_APP_DATA_DIR).",
    )
    parser.add_argument(
        "--plugin-data",
        default=None,
        help="Target an explicit plugin state directory (absolute path; overrides PLUGIN_DATA).",
    )
    sub = parser.add_subparsers(dest="command")

    p_en = sub.add_parser("enable-unified", help="Enable unified rollup and export history immediately.", allow_abbrev=False)
    p_en.add_argument("--label", default=None, help="Optional profile label (1-32 ASCII chars).")
    p_en.add_argument("--format", choices=("text", "json"), default="text")

    p_dis = sub.add_parser("disable-unified", help="Disable unified rollup and delete active + archive rollups.", allow_abbrev=False)
    p_dis.add_argument("--format", choices=("text", "json"), default="text")

    p_lbl = sub.add_parser("set-label", help="Set optional profile label for multi-profile unified views.", allow_abbrev=False)
    p_lbl.add_argument("label", help="Profile label (1-32 ASCII chars).")
    p_lbl.add_argument("--format", choices=("text", "json"), default="text")

    p_clbl = sub.add_parser("clear-label", help="Clear the profile label.", allow_abbrev=False)
    p_clbl.add_argument("--format", choices=("text", "json"), default="text")

    p_host = sub.add_parser("set-host", help="Inspect or update per-profile host.json overrides (mode 0600).", allow_abbrev=False)
    p_host.add_argument("--disable-quota", default=None)
    p_host.add_argument("--cli-bin", default=None)
    p_host.add_argument("--cli-settings-path", default=None)
    p_host.add_argument("--disable-self-update", default=None)
    p_host.add_argument("--model-catalog", default=None)
    p_host.add_argument("--clear", action="append", choices=sorted(preferences.HOST_CONFIG_KEYS))
    p_host.add_argument("--format", choices=("text", "json"), default="text")

    p_exp = sub.add_parser("export-rollup", help="Export this profile's Format 1 SQLite rollup.", allow_abbrev=False)
    p_exp.add_argument("--background", action="store_true", help="Non-blocking debounced background export.")
    p_exp.add_argument("--budget", type=float, default=None, help="Internal wall-clock budget in seconds for background export.")
    p_exp.add_argument("--format", choices=("text", "json"), default="text")

    p_lst = sub.add_parser("list-rollups", help="List discovered active rollups and archive count (read-only).", allow_abbrev=False)
    p_lst.add_argument("--format", choices=("text", "json"), default="text")

    p_del = sub.add_parser("delete-rollup", help="Delete active and archive rollups for a profile.", allow_abbrev=False)
    p_del.add_argument("source_id", nargs="?", default=None, help="16-char lowercase hex source_id (defaults to current profile).")
    p_del.add_argument("--harness", choices=list(unified_rollup.HARNESS_ORDER), default=None)
    p_del.add_argument("--format", choices=("text", "json"), default="text")

    p_env = sub.add_parser("print-rollup-env", help="Print OS-native TOKEN_USAGE_ROLLUP_DIR environment snippet.", allow_abbrev=False)
    p_env.add_argument("--shell", choices=("auto", "sh", "fish", "systemd", "launchd", "powershell", "cmd"), default="auto")

    p_un = sub.add_parser("prepare-uninstall", help="Restore host configs and remove rollups before uninstalling.", allow_abbrev=False)
    p_un.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompts.")
    p_un.add_argument("--remove-state", action="store_true", help="Also remove allowlisted plugin state files.")
    p_un.add_argument("--format", choices=("text", "json"), default="text")

    p_cli = sub.add_parser("install-cli", help="Install or remove the optional token-usage-ctl PATH launcher.", allow_abbrev=False)
    p_cli.add_argument("--dir", default=None, help="Target directory (default: ~/.local/bin).")
    p_cli.add_argument("--remove", action="store_true", help="Remove the installed launcher.")
    p_cli.add_argument("--format", choices=("text", "json"), default="text")

    return parser


def main(argv: Optional[Sequence[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        app_dir, plugin_data, rest = _extract_profile_opts(raw_argv)
        eff_env = _build_env_with_profile(env, app_dir, plugin_data)
        preferences.require_valid_profile(env=eff_env)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    norm_argv = _normalize_argv(rest)

    if not norm_argv:
        return _run_wizard(eff_env)

    parser = _build_parser()
    args = parser.parse_args(norm_argv)
    cmd = args.command
    if cmd == "enable-unified":
        return _cmd_enable_unified(args, eff_env)
    if cmd == "disable-unified":
        return _cmd_disable_unified(args, eff_env)
    if cmd == "set-label":
        return _cmd_set_label(args.label, args.format, eff_env)
    if cmd == "clear-label":
        return _cmd_set_label("", args.format, eff_env)
    if cmd == "set-host":
        return _cmd_set_host(args, eff_env)
    if cmd == "export-rollup":
        return _cmd_export_rollup(args, eff_env)
    if cmd == "list-rollups":
        return _cmd_list_rollups(args, eff_env)
    if cmd == "delete-rollup":
        return _cmd_delete_rollup(args, eff_env)
    if cmd == "print-rollup-env":
        return _cmd_print_rollup_env(args, eff_env)
    if cmd == "prepare-uninstall":
        return _cmd_prepare_uninstall(args, eff_env)
    if cmd == "install-cli":
        return _cmd_install_cli(args, eff_env)
    return _run_wizard(eff_env)


if __name__ == "__main__":
    raise SystemExit(main())
