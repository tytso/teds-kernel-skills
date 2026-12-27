#!/bin/bash

case "$1" in
    install)
	echo "Installing the official version of token-usage"
	agy plugin install https://github.com/tytso/agy-token-usage
	;;
    install-dev)
	echo "Installing the development version of token-usage"
	agy plugin install ./agy-plugins/token-usage
	;;
    uninstall)
	echo "Uninstalling the token-usage plugin"
	agy plugin uninstall token-usage
	;;
    *)
	echo "Usage: $0 install|install-dev|uninstall"
	exit 1
esac

