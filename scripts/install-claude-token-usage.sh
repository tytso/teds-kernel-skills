#!/bin/bash

case "$1" in
    install)
	echo "Installing the official version of token-usage"
	claude plugin marketplace add https://github.com/tytso/claude-token-usage
	if [ $? -ne 0 ] ; then
	    claude plugin marketplace remove teds-token-usage
	    claude plugin marketplace add https://github.com/tytso/claude-token-usage
	fi
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    install-dev)
	echo "Installing the development version of token-usage"
	claude plugin marketplace add ./claude-plugins/token-usage
	if [ $? -ne 0 ] ; then
	    claude plugin marketplace remove teds-token-usage
	    claude plugin marketplace add ./claude-plugins/token-usage
	fi
	claude plugin install token-usage@teds-token-usage
	claude plugin update token-usage
	;;
    uninstall)
	echo "Uninstalling the token-usage plugin"
	v=$(claude plugin list --json | jq '.[] | select(.id | startswith("token-usage@")) | .version' | sed -e 's/^\"//' -e 's/\"$//')
	if [ -n "$v" ] ; then
	    set -vx
	    ls -l ~/.claude/plugins/cache/teds-token-usage/token-usage/$v/scripts
	    T="$HOME/.claude/plugins/cache/teds-token-usage/token-usage/$v/scripts/token_usage.py"
	    if [ -f $T ]; then
		python3 $T --disable-statusline
		python3 $T --set-pref prompt_titles=false
	    fi
	    D="$HOME/.claude/plugins/cache/teds-token-usage/token-usage/$v/scripts/detailed_report.py"
	    if [ -f $D ]; then
		python3 $D --disable-panel-permissions
		python3 $D --disable-excerpts
		python3 $D --disable-detailed-panel-permissions
	    fi
	fi
	claude plugin marketplace remove teds-token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall"
	exit 1
esac

