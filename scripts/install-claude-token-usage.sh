#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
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
	ADMIN=""
	if command -v jq >/dev/null 2>&1; then
	    v=$(claude plugin list --json 2>/dev/null | jq -r '.[] | select(.id | startswith("token-usage@")) | .version' | head -n 1 || true)
	    if [ -n "$v" ] && [ -f "$CLAUDE_DIR/plugins/cache/teds-token-usage/token-usage/$v/scripts/token_usage_admin.py" ]; then
		ADMIN="$CLAUDE_DIR/plugins/cache/teds-token-usage/token-usage/$v/scripts/token_usage_admin.py"
	    fi
	fi
	if [ -z "$ADMIN" ] && [ -f "$REPO_ROOT/claude-plugins/token-usage/scripts/token_usage_admin.py" ]; then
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
