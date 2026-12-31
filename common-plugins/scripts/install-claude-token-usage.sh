#!/bin/bash
# Developer-only helper for Claude Code token-usage testing.
# Never reference this script in user-facing documentation, skills, or plugin code.
set -euo pipefail

resolve_script_dir() {
    local src="$1" dir target hops=0
    while [ -L "$src" ] && [ "$hops" -lt 40 ]; do
        hops=$((hops + 1))
        dir="$(CDPATH= cd -P -- "$(dirname -- "$src")" >/dev/null 2>&1 && pwd -P)" || return 1
        target="$(readlink -- "$src")" || return 1
        case "$target" in
            /*) src="$target" ;;
            *)  src="$dir/$target" ;;
        esac
    done
    CDPATH= cd -P -- "$(dirname -- "$src")" >/dev/null 2>&1 && pwd -P
}

is_repo_root() {
    [ -d "$1/common-plugins/scripts" ] &&
        [ -d "$1/agy-plugins/token-usage" ] &&
        [ -d "$1/claude-plugins/token-usage" ] &&
        [ -d "$1/codex-plugins/token-usage" ]
}

find_repo_root() {
    local candidate script_dir
    if candidate="$(git rev-parse --show-toplevel 2>/dev/null)" && is_repo_root "$candidate"; then
        printf '%s\n' "$candidate"
        return 0
    fi
    if script_dir="$(resolve_script_dir "$0")" &&
        candidate="$(CDPATH= cd -P -- "$script_dir/../.." >/dev/null 2>&1 && pwd -P)" &&
        is_repo_root "$candidate"; then
        printf '%s\n' "$candidate"
        return 0
    fi
    return 1
}

is_unisolated_real_home() {
    local rc=0
    python3 -c '
import os, pwd, sys
from pathlib import Path

def abs_clean(raw):
    if not raw or raw.startswith("~") or "\x00" in raw or not os.path.isabs(raw):
        return None
    try:
        return Path(raw).resolve(strict=False)
    except Exception:
        return None

def touches(a, b):
    return a == b or b in a.parents or a in b.parents

try:
    pw_dir = pwd.getpwuid(os.getuid()).pw_dir
except Exception:
    sys.exit(0)
real_home = abs_clean(pw_dir)
cur_home = abs_clean(os.environ.get("HOME", "").strip())
if real_home is None or cur_home is None:
    sys.exit(0)

rollup_raw = os.environ.get("TOKEN_USAGE_ROLLUP_DIR", "").strip()
if rollup_raw:
    eff_rollup = abs_clean(rollup_raw)
    if eff_rollup is None:
        sys.exit(0)
elif sys.platform == "darwin":
    eff_rollup = (cur_home / "Library" / "Application Support" / "token-usage" / "rollups").resolve(strict=False)
else:
    xdg_raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_raw:
        xdg = abs_clean(xdg_raw)
        if xdg is None:
            sys.exit(0)
        eff_rollup = (xdg / "token-usage" / "rollups").resolve(strict=False)
    else:
        eff_rollup = (cur_home / ".local" / "share" / "token-usage" / "rollups").resolve(strict=False)

live_rollups = (
    (real_home / "Library" / "Application Support" / "token-usage").resolve(strict=False),
    (real_home / ".local" / "share" / "token-usage").resolve(strict=False),
)
if eff_rollup == real_home or any(touches(eff_rollup, live) for live in live_rollups):
    sys.exit(0)

cfg_raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
if cfg_raw:
    eff_cfg = abs_clean(cfg_raw)
    if eff_cfg is None:
        sys.exit(0)
else:
    eff_cfg = (cur_home / ".claude").resolve(strict=False)

data_raw = os.environ.get("CLAUDE_PLUGIN_DATA", "").strip()
if data_raw:
    eff_data = abs_clean(data_raw)
    if eff_data is None:
        sys.exit(0)
else:
    eff_data = (eff_cfg / "plugins" / "data" / "token-usage-teds-token-usage").resolve(strict=False)

eff_mp = (eff_cfg / "plugins" / "local-marketplaces" / "teds-token-usage").resolve(strict=False)
live_claude = (real_home / ".claude").resolve(strict=False)
for target in (eff_cfg, eff_data, eff_mp):
    if target == real_home or touches(target, live_claude):
        sys.exit(0)

sys.exit(10)
' 2>/dev/null || rc=$?
    [ "$rc" -ne 10 ]
}

find_claude_admin() {
    python3 -c '
import json, subprocess, sys
from pathlib import Path

cfg = Path(sys.argv[1])
def ver_key(p: Path):
    text = p.name.strip().lstrip("vV").split("+", 1)[0]
    pre = 0 if "-" in text else 1
    parts = text.split("-", 1)[0].split(".")
    nums = tuple(int(x) for x in parts) if all(x.isascii() and x.isdigit() for x in parts) else ()
    return (1 if nums else 0, nums, pre, p.name)

cands = []
for base in (
    cfg / "plugins" / "local-marketplaces" / "teds-token-usage" / "releases",
    cfg / "plugins" / "cache" / "teds-token-usage" / "token-usage",
):
    if base.is_dir():
        for d in sorted((x for x in base.iterdir() if x.is_dir()), key=ver_key, reverse=True):
            p = d / "scripts" / "token_usage_admin.py"
            if p.is_file():
                cands.append(p)
if cands:
    print(cands[0])
' "$1" 2>/dev/null || true
}

REPO_ROOT="$(find_repo_root || true)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"

case "${1:-}" in
    install)
	echo "Installing the official version of token-usage"
	claude plugin marketplace add https://github.com/tytso/claude-token-usage
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    install-dev)
	if [ -z "$REPO_ROOT" ]; then
	    echo "Error: could not locate teds-kernel-skills repository root." >&2
	    exit 1
	fi
	echo "Installing the development version of token-usage"
	claude plugin marketplace add "$REPO_ROOT/claude-plugins/token-usage"
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    uninstall)
	shift
	force=0
	purge_data=0
	for arg in "$@"; do
	    case "$arg" in
		--force) force=1 ;;
		--purge-data) purge_data=1 ;;
		*)
		    echo "Usage: $0 install|install-dev|uninstall [--force] [--purge-data]" >&2
		    exit 2
		    ;;
	    esac
	done
	if [ "$purge_data" -eq 1 ]; then
	    if is_unisolated_real_home; then
		if [ ! -t 0 ]; then
		    echo "Error: refusing --purge-data against real HOME without interactive confirmation." >&2
		    exit 2
		fi
		printf 'Purge Claude Code CLAUDE_PLUGIN_DATA (history_index.sqlite3, preferences.json) and unified rollups in real HOME (%s)? [y/N]: ' "$HOME" >&2
		read -r ans || ans=""
		case "$ans" in
		    y|Y|yes|YES) ;;
		    *) echo "Aborted." >&2; exit 2 ;;
		esac
	    fi
	    ADMIN="$(find_claude_admin "$CLAUDE_DIR")"
	    if [ -z "$ADMIN" ] && [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/claude-plugins/token-usage/scripts/token_usage_admin.py" ]; then
		ADMIN="$REPO_ROOT/claude-plugins/token-usage/scripts/token_usage_admin.py"
	    fi
	    if [ -n "$ADMIN" ] && [ -f "$ADMIN" ]; then
		if ! python3 -I "$ADMIN" prepare-uninstall --yes --remove-state; then
		    if [ "$force" -ne 1 ]; then
			echo "Error: prepare-uninstall failed; aborting uninstall (rerun with 'uninstall --purge-data --force' to proceed anyway)." >&2
			exit 1
		    fi
		    echo "Warning: prepare-uninstall failed; continuing because --force was specified." >&2
		fi
	    fi
	    claude plugin uninstall token-usage@teds-token-usage
	else
	    echo "Uninstalling the token-usage plugin (preserving CLAUDE_PLUGIN_DATA via --keep-data and unified rollups; pass --purge-data to remove them)"
	    claude plugin uninstall --keep-data token-usage@teds-token-usage
	fi
	LIST_JSON="$(claude plugin list --json)"
	if ! python3 -c '
import json, sys
try:
    data = json.loads(sys.argv[1])
except ValueError:
    print("Error: `claude plugin list --json` did not return valid JSON; refusing to remove marketplace.", file=sys.stderr)
    sys.exit(1)
if isinstance(data, list):
    entries = data
elif isinstance(data, dict) and isinstance(data.get("plugins"), list):
    entries = data["plugins"]
elif isinstance(data, dict) and isinstance(data.get("installed"), list):
    entries = data["installed"]
else:
    print("Error: `claude plugin list --json` returned an unexpected JSON shape; refusing to remove marketplace.", file=sys.stderr)
    sys.exit(1)
remaining = [
    e.get("id") for e in entries
    if isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"].endswith("@teds-token-usage")
]
if remaining:
    print(
        f"Error: refusing to remove marketplace teds-token-usage; remaining registration(s): {remaining}",
        file=sys.stderr,
    )
    sys.exit(1)
' "$LIST_JSON"; then
	    exit 1
	fi
	claude plugin marketplace remove teds-token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall [--force] [--purge-data]"
	exit 1
	;;
esac
