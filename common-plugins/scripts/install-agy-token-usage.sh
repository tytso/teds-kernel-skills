#!/bin/bash
# Developer-only helper for Antigravity token-usage testing.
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

app_raw = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
if app_raw:
    eff_profile = abs_clean(app_raw)
    if eff_profile is None:
        sys.exit(0)
else:
    eff_profile = (cur_home / ".gemini" / "antigravity").resolve(strict=False)

targets = [
    eff_profile,
    (cur_home / ".gemini" / "config").resolve(strict=False),
]
plugin_data_raw = os.environ.get("PLUGIN_DATA", "").strip()
if plugin_data_raw:
    eff_data = abs_clean(plugin_data_raw)
    if eff_data is None:
        sys.exit(0)
    targets.append(eff_data)

live_agy = (
    (real_home / ".gemini" / "antigravity").resolve(strict=False),
    (real_home / ".gemini" / "config").resolve(strict=False),
)
for target in targets:
    if target == real_home or any(touches(target, live) for live in live_agy):
        sys.exit(0)

sys.exit(10)
' 2>/dev/null || rc=$?
    [ "$rc" -ne 10 ]
}

REPO_ROOT="$(find_repo_root || true)"

case "${1:-}" in
    install)
	echo "Installing the official version of token-usage"
	agy plugin install https://github.com/tytso/agy-token-usage
	;;
    install-dev)
	if [ -z "$REPO_ROOT" ]; then
	    echo "Error: could not locate teds-kernel-skills repository root." >&2
	    exit 1
	fi
	echo "Installing the development version of token-usage"
	agy plugin install "$REPO_ROOT/agy-plugins/token-usage"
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
		printf 'Purge Antigravity token-usage state and unified rollups in real HOME (%s)? [y/N]: ' "$HOME" >&2
		read -r ans || ans=""
		case "$ans" in
		    y|Y|yes|YES) ;;
		    *) echo "Aborted." >&2; exit 2 ;;
		esac
	    fi
	    ADMIN="$HOME/.gemini/config/plugins/token-usage/scripts/token_usage_admin.py"
	    if [ ! -f "$ADMIN" ] && [ -n "$REPO_ROOT" ]; then
		ADMIN="$REPO_ROOT/agy-plugins/token-usage/scripts/token_usage_admin.py"
	    fi
	    if [ -f "$ADMIN" ]; then
		if ! python3 -I "$ADMIN" prepare-uninstall --yes --remove-state; then
		    if [ "$force" -ne 1 ]; then
			echo "Error: prepare-uninstall failed; aborting uninstall (rerun with 'uninstall --purge-data --force' to proceed anyway)." >&2
			exit 1
		    fi
		    echo "Warning: prepare-uninstall failed; continuing because --force was specified." >&2
		fi
	    fi
	else
	    echo "Uninstalling the token-usage plugin (preserving profile state and unified rollups; pass --purge-data to remove them)"
	fi
	agy plugin uninstall token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall [--force] [--purge-data]"
	exit 1
	;;
esac
