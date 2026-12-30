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
	force=0
	if [ "${2:-}" = "--force" ]; then
	    force=1
	elif [ -n "${2:-}" ]; then
	    echo "Usage: $0 install|install-dev|uninstall [--force]" >&2
	    exit 2
	fi
	echo "Uninstalling the token-usage plugin"
	ADMIN="$HOME/.gemini/config/plugins/token-usage/scripts/token_usage_admin.py"
	if [ ! -f "$ADMIN" ] && [ -n "$REPO_ROOT" ]; then
	    ADMIN="$REPO_ROOT/agy-plugins/token-usage/scripts/token_usage_admin.py"
	fi
	if [ -f "$ADMIN" ]; then
	    if ! python3 -I "$ADMIN" prepare-uninstall --yes; then
		if [ "$force" -ne 1 ]; then
		    echo "Error: prepare-uninstall failed; aborting uninstall (rerun with 'uninstall --force' to proceed anyway)." >&2
		    exit 1
		fi
		echo "Warning: prepare-uninstall failed; continuing because --force was specified." >&2
	    fi
	fi
	agy plugin uninstall token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall [--force]"
	exit 1
	;;
esac
