#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

case "${1:-}" in
    install)
	echo "Installing the official version of token-usage"
	agy plugin install https://github.com/tytso/agy-token-usage
	;;
    install-dev)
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
	if [ ! -f "$ADMIN" ]; then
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
