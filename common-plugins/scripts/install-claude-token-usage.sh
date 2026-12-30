#!/bin/bash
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

REPO_ROOT="$(find_repo_root || true)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"

case "${1:-}" in
    install)
	echo "Installing the official version of token-usage"
	if ! claude plugin marketplace add https://github.com/tytso/claude-token-usage; then
	    claude plugin marketplace remove teds-token-usage || true
	    claude plugin marketplace add https://github.com/tytso/claude-token-usage
	fi
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    install-dev)
	if [ -z "$REPO_ROOT" ]; then
	    echo "Error: could not locate teds-kernel-skills repository root." >&2
	    exit 1
	fi
	echo "Installing the development version of token-usage"
	if ! claude plugin marketplace add "$REPO_ROOT/claude-plugins/token-usage"; then
	    claude plugin marketplace remove teds-token-usage || true
	    claude plugin marketplace add "$REPO_ROOT/claude-plugins/token-usage"
	fi
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    uninstall)
	force=0
	if [ "${2:-}" = "--force" ]; then
	    force=1
	elif [ -n "${2:-}" ]; then
	    echo "Usage: $0 install|install-dev|uninstall [--force]" >&2
	    exit 2
	fi
	echo "Uninstalling the token-usage plugin"
	ADMIN="$(python3 -c '
import os, sys
from pathlib import Path

cache = Path(sys.argv[1]) / "plugins" / "cache" / "teds-token-usage" / "token-usage"
def ver_key(p: Path):
    text = p.name.strip().lstrip("vV").split("+", 1)[0]
    pre = 0 if "-" in text else 1
    parts = text.split("-", 1)[0].split(".")
    nums = tuple(int(x) for x in parts) if all(x.isascii() and x.isdigit() for x in parts) else ()
    return (1 if nums else 0, nums, pre, p.name)
if cache.is_dir():
    cands = [d for d in cache.iterdir() if d.is_dir() and (d / "scripts" / "token_usage_admin.py").is_file()]
    cands.sort(key=ver_key, reverse=True)
    if cands:
        print(cands[0] / "scripts" / "token_usage_admin.py")
' "$CLAUDE_DIR" 2>/dev/null || true)"
	if [ -z "$ADMIN" ] && [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/claude-plugins/token-usage/scripts/token_usage_admin.py" ]; then
	    ADMIN="$REPO_ROOT/claude-plugins/token-usage/scripts/token_usage_admin.py"
	fi
	if [ -n "$ADMIN" ] && [ -f "$ADMIN" ]; then
	    if ! python3 -I "$ADMIN" prepare-uninstall --yes; then
		if [ "$force" -ne 1 ]; then
		    echo "Error: prepare-uninstall failed; aborting uninstall (rerun with 'uninstall --force' to proceed anyway)." >&2
		    exit 1
		fi
		echo "Warning: prepare-uninstall failed; continuing because --force was specified." >&2
	    fi
	fi
	claude plugin uninstall token-usage@teds-token-usage || true
	claude plugin marketplace remove teds-token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall [--force]"
	exit 1
	;;
esac
