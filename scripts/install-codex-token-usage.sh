#!/bin/bash

case "$1" in
    install)
	echo "Installing the official version of token-usage"
	codex plugin marketplace add https://github.com/tytso/codex-token-usage
	if [ $? -ne 0 ] ; then
	    codex plugin marketplace remove teds-token-usage
	    codex plugin marketplace add https://github.com/tytso/codex-token-usage
	fi
	codex plugin add token-usage@teds-token-usage
	;;
    install-dev)
	echo "Installing the development version of token-usage"
	codex plugin marketplace add ./codex-plugins/token-usage
	if [ $? -ne 0 ] ; then
	    codex plugin marketplace remove teds-token-usage
	    codex plugin marketplace add ./codex-plugins/token-usage
	fi
	codex plugin add token-usage@teds-token-usage
	;;
    uninstall)
	echo "Uninstalling the token-usage plugin"
	codex plugin marketplace remove teds-token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall"
	exit 1
esac

