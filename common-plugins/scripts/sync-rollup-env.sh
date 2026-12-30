#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Theodore Y. Ts'o <tytso@mit.edu>
#
# Print or apply a hardened TOKEN_USAGE_ROLLUP_DIR environment snippet so GUI
# desktop apps and terminal sessions share the same unified rollup directory.
#
# Read-only by default; pass --apply to write the systemd environment.d file
# (Linux) or run launchctl setenv (macOS).
#
# Usage: common-plugins/scripts/sync-rollup-env.sh [--dir ABS_PATH] [--apply] [--target auto|systemd|launchd|shell] [--env-dir DIR]

set -euo pipefail

apply=0
target="auto"
rollup_dir=""
env_dir_override=""

usage() {
    cat <<'EOF'
Usage: common-plugins/scripts/sync-rollup-env.sh [OPTIONS]

Print (default, read-only) or apply a TOKEN_USAGE_ROLLUP_DIR setting for GUI
desktop apps and shells so all token-usage variants share one rollup directory.

Options:
  --dir ABS_PATH     Absolute rollup directory path (default: current
                     TOKEN_USAGE_ROLLUP_DIR or OS default)
  --apply            Write systemd environment.d file (Linux) or call
                     launchctl setenv (macOS); read-only when omitted
  --target MODE      auto (default), systemd, launchd, or shell
  --env-dir DIR      Override systemd environment.d directory (for testing)
  -h, --help         Show this help
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dir)
            if [ $# -lt 2 ]; then
                echo "Error: --dir requires a path argument" >&2
                exit 2
            fi
            rollup_dir="$2"
            shift 2
            ;;
        --apply)
            apply=1
            shift
            ;;
        --target)
            if [ $# -lt 2 ]; then
                echo "Error: --target requires a value" >&2
                exit 2
            fi
            target="$2"
            shift 2
            ;;
        --env-dir)
            if [ $# -lt 2 ]; then
                echo "Error: --env-dir requires a directory" >&2
                exit 2
            fi
            env_dir_override="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: unknown option: $1" >&2
            exit 2
            ;;
    esac
done

case "$target" in
    auto|systemd|launchd|shell) ;;
    *)
        echo "Error: invalid --target '$target' (expected auto, systemd, launchd, or shell)" >&2
        exit 2
        ;;
esac

if [ "$target" = "auto" ]; then
    case "$(uname -s)" in
        Darwin) target="launchd" ;;
        Linux)  target="systemd" ;;
        *)      target="shell" ;;
    esac
fi

if [ -z "$rollup_dir" ]; then
    if [ -n "${TOKEN_USAGE_ROLLUP_DIR:-}" ]; then
        rollup_dir="$TOKEN_USAGE_ROLLUP_DIR"
    elif [ "$(uname -s)" = "Darwin" ]; then
        rollup_dir="$HOME/Library/Application Support/token-usage/rollups"
    elif [ -n "${XDG_DATA_HOME:-}" ] && [ "${XDG_DATA_HOME#/}" != "$XDG_DATA_HOME" ]; then
        rollup_dir="$XDG_DATA_HOME/token-usage/rollups"
    else
        rollup_dir="$HOME/.local/share/token-usage/rollups"
    fi
fi

# The plugins accept a leading ~/ too, but systemd and launchd would pass it on unexpanded.
case "$rollup_dir" in
    "~/"*) rollup_dir="$HOME/${rollup_dir#"~/"}" ;;
esac

# Strictly validate rollup_dir against injection, control chars, traversal, forbidden roots, and symlinks.
validate_path() {
    local p="$1"
    local label="$2"
    local is_rollup="${3:-0}"
    if [ -z "$p" ]; then
        echo "Error: $label must not be empty" >&2
        exit 2
    fi
    if [ "${p#/}" = "$p" ]; then
        echo "Error: $label must be an absolute path" >&2
        exit 2
    fi
    # Reject newlines, CR, control characters, quotes, colons, UNC //, shell/systemd metacharacters,
    # ${...}, path traversal, and (for rollup_dir) forbidden roots (/, $HOME, /tmp, /private/tmp).
    if ! python3 -c '
import os, sys
p = sys.argv[1]
is_rollup = sys.argv[2] == "1"
if any(ord(c) < 0x20 or ord(c) == 0x7f or (0x80 <= ord(c) <= 0x9f) for c in p):
    sys.exit(1)
if p != p.strip():
    sys.exit(1)
if p.startswith("//") or p.startswith("\\\\") or p.startswith("/\\") or p.startswith("\\/"):
    sys.exit(1)
if any(ch in p for ch in (":", "$", "`", "\"", "\x27", "\\", ";", "|", "&", "<", ">", "*", "?", "#", "\n", "\r", "\t")):
    sys.exit(1)
parts = p.split("/")
if ".." in parts:
    sys.exit(1)
if len(p) > 1024:
    sys.exit(1)
norm = os.path.abspath(p)
if is_rollup:
    forbidden = {"/", "/tmp", "/private/tmp"}
    home = os.environ.get("HOME", "").strip()
    if home:
        forbidden.add(os.path.abspath(home))
    if norm == os.path.dirname(norm) or norm in forbidden:
        sys.exit(1)
' "$p" "$is_rollup"; then
        echo "Error: $label is invalid, forbidden, or contains unsafe characters" >&2
        exit 2
    fi
    if [ -L "$p" ]; then
        echo "Error: $label must not be a symlink: $p" >&2
        exit 2
    fi
    # Walk existing parent components to reject untrusted symlinks (matching unified_rollup.py).
    if ! python3 -c '
import os, stat, sys
from pathlib import Path

p = os.path.abspath(sys.argv[1])
overflow_uid = None
if sys.platform.startswith("linux"):
    try:
        uid_map = Path("/proc/self/uid_map").read_text(encoding="ascii")
        root_mapped = any(
            len(parts) == 3 and int(parts[1]) <= 0 < int(parts[1]) + int(parts[2])
            for parts in (line.split() for line in uid_map.splitlines())
        )
        if not root_mapped:
            overflow_uid = 65534
            try:
                overflow_uid = int(Path("/proc/sys/kernel/overflowuid").read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                pass
    except (OSError, ValueError):
        pass

exact_os_links = {"/tmp", "/var", "/var/tmp", "/var/run", "/home", "/usr"}
cur = os.path.dirname(p)
while cur and cur != "/":
    if os.path.lexists(cur):
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            allowed = st.st_uid == 0 or (
                overflow_uid is not None
                and st.st_uid == overflow_uid
                and (cur in exact_os_links or (cur.startswith("/lib") and "/" not in cur[1:]))
            )
            if not allowed:
                sys.stderr.write(f"Error: traverses untrusted symlink: {cur}\n")
                sys.exit(1)
    parent = os.path.dirname(cur)
    if parent == cur:
        break
    cur = parent
' "$p"; then
        exit 2
    fi
}

validate_path "$rollup_dir" "TOKEN_USAGE_ROLLUP_DIR" 1

if [ "$target" = "systemd" ]; then
    # The XDG specification says to ignore a relative XDG_CONFIG_HOME.
    config_home="$HOME/.config"
    case "${XDG_CONFIG_HOME:-}" in
        /*) config_home="$XDG_CONFIG_HOME" ;;
    esac
    env_dir="${env_dir_override:-$config_home/environment.d}"
    validate_path "$env_dir" "environment.d directory" 0
    conf_file="$env_dir/90-token-usage.conf"
    if [ "$apply" -eq 0 ]; then
        cat <<EOF
# Read-only preview (pass --apply to write $conf_file):
# File: $conf_file
TOKEN_USAGE_ROLLUP_DIR="$rollup_dir"

# Shell snippet (bash/zsh):
export TOKEN_USAGE_ROLLUP_DIR='$rollup_dir'
EOF
        exit 0
    fi
    if [ -L "$conf_file" ]; then
        echo "Error: refusing to overwrite symlink: $conf_file" >&2
        exit 2
    fi
    if [ ! -d "$env_dir" ]; then
        mkdir -p "$env_dir"
        chmod 700 "$env_dir"
    fi
    if [ -L "$env_dir" ]; then
        echo "Error: refusing to write into symlink directory: $env_dir" >&2
        exit 2
    fi
    tmp_conf="$(mktemp "$env_dir/.90-token-usage.conf.XXXXXX")"
    trap 'rm -f "$tmp_conf"' EXIT
    chmod 600 "$tmp_conf"
    printf 'TOKEN_USAGE_ROLLUP_DIR="%s"\n' "$rollup_dir" > "$tmp_conf"
    mv -f "$tmp_conf" "$conf_file"
    trap - EXIT
    echo "Wrote $conf_file (mode 0600)."
    echo "Log out and back in (or restart your desktop session) so GUI apps inherit TOKEN_USAGE_ROLLUP_DIR."
elif [ "$target" = "launchd" ]; then
    if [ "$apply" -eq 0 ]; then
        cat <<EOF
# Read-only preview (pass --apply to set in current macOS GUI session):
launchctl setenv TOKEN_USAGE_ROLLUP_DIR '$rollup_dir'

# Shell snippet (zsh/bash):
export TOKEN_USAGE_ROLLUP_DIR='$rollup_dir'
EOF
        exit 0
    fi
    launchctl setenv TOKEN_USAGE_ROLLUP_DIR "$rollup_dir"
    echo "Applied via launchctl setenv TOKEN_USAGE_ROLLUP_DIR. Restart GUI desktop apps to pick it up."
else
    if [ "$apply" -eq 1 ]; then
        echo "Error: --apply is supported only for systemd (Linux) or launchd (macOS)." >&2
        exit 2
    fi
    printf "export TOKEN_USAGE_ROLLUP_DIR='%s'\n" "$rollup_dir"
fi
