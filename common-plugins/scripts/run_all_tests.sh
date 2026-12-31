#!/usr/bin/env bash
# Run every test suite and validator in this repository, then summarize.
#
# Run this before every push: the mirror workflow publishes each
# token-usage variant on push to main without running any tests.
#
# The panel (ui/app.html) tests need Node. They skip when it is missing,
# which would let a push go out with the panel untested, so this script
# fails without Node unless --allow-missing-node is given. It sets
# TOKEN_USAGE_REQUIRE_NODE=1 so that tests which honor it fail instead of
# skipping.
#
# Usage: common-plugins/scripts/run_all_tests.sh [--allow-missing-node] [--release-rehearse]
#
#   --allow-missing-node  Allow skipping panel JavaScript tests when Node is absent.
#   --release-rehearse    Also run developer signing round-trip and real-host
#                         end-to-end update rehearsal (requires OpenSSL >= 3.5
#                         and local agy, claude, and codex CLIs).

set -u

allow_missing_node=0
release_rehearse=0
for arg in "$@"; do
    case "$arg" in
        --allow-missing-node) allow_missing_node=1 ;;
        --release-rehearse) release_rehearse=1 ;;
        -h|--help)
            sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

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

unset CDPATH
if ! root="$(find_repo_root)"; then
    echo "error: could not locate teds-kernel-skills repository root." >&2
    exit 1
fi
cd "$root" || exit 1

variants="agy-plugins/token-usage claude-plugins/token-usage codex-plugins/token-usage"
shared_files="scripts/self_update.py scripts/release_manifest.py scripts/signature_verify.py scripts/trust_state.py scripts/_vendor/ed25519.py scripts/_vendor/mldsa.py scripts/_vendor/VENDORED.md scripts/cost_attribution.py scripts/unified_rollup.py tests/test_release_manifest.py tests/test_self_update.py tests/test_signature_verify.py tests/test_trust_state.py tests/test_cost_attribution.py tests/test_unified_rollup.py"

logdir=$(mktemp -d "${TMPDIR:-/tmp}/run-all-tests.XXXXXX")
trap 'rm -rf "$logdir"' EXIT

real_home="$HOME"

# Snapshot the user's real default rollup directory before running any tests
# so we can assert no test ever writes outside the isolated temporary rollup dir.
if [ "$(uname -s)" = "Darwin" ]; then
    real_rollup_dir="$real_home/Library/Application Support/token-usage/rollups"
elif [ -n "${XDG_DATA_HOME:-}" ] && [ "${XDG_DATA_HOME#/}" != "$XDG_DATA_HOME" ]; then
    real_rollup_dir="$XDG_DATA_HOME/token-usage/rollups"
else
    real_rollup_dir="$real_home/.local/share/token-usage/rollups"
fi

snapshot_rollup_dir() {
    python3 -c '
import os, sys
d = sys.argv[1]
try:
    root_st = os.lstat(d)
except FileNotFoundError:
    print("MISSING")
    sys.exit(0)
except OSError:
    print(("DIR_ERR", -1, -1, -1, -1))
    sys.exit(0)
print(("DIR", root_st.st_mode, root_st.st_ino, root_st.st_size, root_st.st_mtime_ns))
entries = []
for root, dirs, files in os.walk(d):
    dirs.sort()
    files.sort()
    for name in dirs + files:
        p = os.path.join(root, name)
        try:
            st = os.lstat(p)
            entries.append((os.path.relpath(p, d), st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            entries.append((os.path.relpath(p, d), -1, -1, -1, -1))
for e in entries:
    print(e)
' "$real_rollup_dir"
}

canary_before=$(snapshot_rollup_dir)

snapshot_launchers() {
    python3 -c '
import os, sys
home, path_env = sys.argv[1], sys.argv[2]
dirs = [os.path.join(home, ".local", "bin")] + [p for p in path_env.split(os.pathsep) if p]
seen = set()
entries = []
for d in dirs:
    key = os.path.normcase(os.path.abspath(d))
    if key in seen:
        continue
    seen.add(key)
    for name in ("token-usage-ctl", "token-usage-ctl.cmd"):
        p = os.path.join(d, name)
        try:
            st = os.lstat(p)
            entries.append((p, st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            pass
        except OSError:
            entries.append((p, -1, -1, -1, -1))
for e in sorted(entries):
    print(e)
' "$real_home" "${PATH:-}"
}

launcher_canary_before=$(snapshot_launchers)
failed=()
skipped_steps=()
step_no=0

# run_step NAME COMMAND...: run COMMAND, keep its output, report pass/fail.
run_step() {
    local name=$1
    shift
    step_no=$((step_no + 1))
    local log="$logdir/$step_no.log"
    printf '%-55s ' "$name"
    if "$@" >"$log" 2>&1; then
        echo "ok"
    else
        echo "FAILED"
        failed+=("$name")
        sed 's/^/    /' "$log" | tail -40
    fi
    # Show unittest skip reasons so a skipped panel test is never silent.
    grep -E "\.\.\. skipped " "$log" | sed 's/^/    skipped: /' || true
}

skip_step() {
    printf '%-55s skipped (%s)\n' "$1" "$2"
    skipped_steps+=("$1: $2")
}

if command -v node >/dev/null 2>&1; then
    export TOKEN_USAGE_REQUIRE_NODE=1
elif [ "$allow_missing_node" -eq 1 ]; then
    echo "warning: node not found; panel JavaScript tests will be skipped" >&2
else
    echo "error: node not found; the panel tests need it." >&2
    echo "Install Node, or rerun with --allow-missing-node to skip them." >&2
    exit 1
fi

# Variables that an agent session or the user's shell may set and that change
# what the plugins read, write or report. List each one: a TOKEN_USAGE_*
# wildcard would also drop TOKEN_USAGE_REQUIRE_NODE, and missing-Node failures
# would silently turn into skips.
isolated_vars="
    XDG_CONFIG_HOME XDG_DATA_HOME
    PLUGIN_DATA PLUGIN_ROOT
    AGY_BIN ANTIGRAVITY_AGENTAPI_EXE ANTIGRAVITY_APP_DATA_DIR
    ANTIGRAVITY_CONVERSATION_ID ANTIGRAVITY_CSRF_TOKEN ANTIGRAVITY_LS_ADDRESS
    ANTIGRAVITY_TRANSCRIPT_PATH
    CLAUDE_BIN CLAUDE_CODE_EXECPATH CLAUDE_CODE_SESSION_ID CLAUDE_CONFIG_DIR
    CLAUDE_PLUGIN_DATA CLAUDE_PLUGIN_ROOT CLAUDE_PROJECT_DIR
    CLAUDE_SESSION_ID CODEX_BIN CODEX_HOME CODEX_THREAD_ID
    TOKEN_USAGE_AGY_SETTINGS_FILE TOKEN_USAGE_ALLOWED_APP_DATA_DIRS
    TOKEN_USAGE_APP_HTML TOKEN_USAGE_BILLING_CHANNEL TOKEN_USAGE_CLAUDE_BIN
    TOKEN_USAGE_CLAUDE_SETTINGS_FILE TOKEN_USAGE_CODEX_BIN
    TOKEN_USAGE_CODEX_CONFIG_FILE TOKEN_USAGE_DISABLE_PREFS_WRITE
    TOKEN_USAGE_CURRENT_SESSION_ONLY TOKEN_USAGE_DISABLE_LEADERBOARD
    TOKEN_USAGE_DISABLE_QUOTA TOKEN_USAGE_DISABLE_SELF_UPDATE
    TOKEN_USAGE_DISABLE_UNIFIED_ROLLUP
    TOKEN_USAGE_HIDE_SIDEBAR TOKEN_USAGE_INDEX_DB
    TOKEN_USAGE_MAX_TRANSCRIPT_BYTES TOKEN_USAGE_MODEL_CATALOG
    TOKEN_USAGE_MODEL_CONTEXT_LIMITS TOKEN_USAGE_MODEL_PRICING
    TOKEN_USAGE_PLUGIN_DATA TOKEN_USAGE_PLUGIN_ROOT
    TOKEN_USAGE_PRECISION_HOOKS TOKEN_USAGE_PREFS_FILE
    TOKEN_USAGE_PRICING_FILE TOKEN_USAGE_SHOW_SIDEBAR
    TOKEN_USAGE_STATUSLINE_SERVER TOKEN_USAGE_TELEMETRY_DIR
    TOKEN_USAGE_UPDATE_REF TOKEN_USAGE_UPDATE_REPO TOKEN_USAGE_UPDATE_STATE_DIR
"

# Filter out any PATH directory containing an installed token-usage-ctl
# launcher so prepare-uninstall tests can never discover or remove the user's
# real launcher. If python3 or node lives in a filtered directory, expose only
# that binary via a symlink in sandbox_bin.
build_isolated_path() {
    local sandbox_bin="$1"
    local out="" dir old_ifs="$IFS" tool tool_path
    IFS=':'
    for dir in ${PATH:-}; do
        [ -n "$dir" ] || continue
        if [ -e "$dir/token-usage-ctl" ] || [ -L "$dir/token-usage-ctl" ] ||
            [ -e "$dir/token-usage-ctl.cmd" ] || [ -L "$dir/token-usage-ctl.cmd" ]; then
            continue
        fi
        out="${out:+$out:}$dir"
    done
    IFS="$old_ifs"
    for tool in python3 node; do
        tool_path="$(command -v "$tool" 2>/dev/null || true)"
        if [ -n "$tool_path" ] && ! PATH="$out" command -v "$tool" >/dev/null 2>&1; then
            mkdir -p "$sandbox_bin"
            ln -sf "$tool_path" "$sandbox_bin/$tool"
            case ":$out:" in
                *":$sandbox_bin:"*) ;;
                *) out="$sandbox_bin${out:+:$out}" ;;
            esac
        fi
    done
    printf '%s\n' "$out"
}

# Run a Python step without those variables, and with its own empty HOME,
# launcher-free PATH, and rollup directory, so that no test can read or change
# the user's real data (even if it forgets to mock HOME) or see what an earlier
# step left behind.
run_isolated_py() {
    local sandbox="$logdir/sandbox.$step_no"
    mkdir -p "$sandbox/home" "$sandbox/rollups"
    chmod 700 "$sandbox/home" "$sandbox/rollups"
    local isolated_path
    isolated_path="$(build_isolated_path "$sandbox/bin")"
    local unset_args=() var
    for var in $isolated_vars; do
        unset_args+=(-u "$var")
    done
    env "${unset_args[@]}" \
        HOME="$sandbox/home" \
        PATH="$isolated_path" \
        TOKEN_USAGE_ROLLUP_DIR="$sandbox/rollups" \
        "$@"
}

run_step "model catalog sync check" run_isolated_py python3 common-plugins/scripts/sync_model_catalog.py --check
run_step "repository script tests" run_isolated_py python3 -m unittest discover -v -s common-plugins/scripts/tests

for v in $variants; do
    run_step "$v tests" run_isolated_py sh -c "cd '$v' && python3 -m unittest discover -v -s tests"
done

for f in $shared_files; do
    run_step "shared file identical: $f" sh -c \
        "cmp agy-plugins/token-usage/$f claude-plugins/token-usage/$f && cmp agy-plugins/token-usage/$f codex-plugins/token-usage/$f"
done

run_step "cross-variant unified version agreement" run_isolated_py python3 -c '
import json, re, sys
from pathlib import Path
layout = {
    "agy": ("agy-plugins/token-usage", "plugin.json"),
    "claude": ("claude-plugins/token-usage", ".claude-plugin/plugin.json"),
    "codex": ("codex-plugins/token-usage", ".codex-plugin/plugin.json"),
}
found = {}
for host, (base, man) in layout.items():
    root = Path(base)
    mv = json.loads((root / man).read_text(encoding="utf-8"))["version"]
    pv = re.search(r"PLUGIN_VERSION\s*=\s*\"([^\"]+)\"", (root / "scripts/preferences.py").read_text(encoding="utf-8")).group(1)
    av = re.search(r"APP_VERSION\s*=\s*\"([^\"]+)\"", (root / "ui/app.html").read_text(encoding="utf-8")).group(1)
    if not (mv == pv == av):
        sys.exit(f"{host}: version mismatch manifest={mv} PLUGIN_VERSION={pv} APP_VERSION={av}")
    found[host] = mv
if len(set(found.values())) != 1:
    sys.exit(f"Cross-variant version mismatch: {found}")
'

if command -v agy >/dev/null 2>&1; then
    run_step "agy plugin validate --strict" agy plugin validate agy-plugins/token-usage --strict
else
    skip_step "agy plugin validate --strict" "agy not installed"
fi

if command -v claude >/dev/null 2>&1; then
    run_step "claude plugin validate" claude plugin validate claude-plugins/token-usage
else
    skip_step "claude plugin validate" "claude not installed"
fi

if [ "$release_rehearse" -eq 1 ]; then
    run_step "release signing round-trip (OpenSSL 3.5+)" \
        python3 common-plugins/scripts/dev_test_release_signing.py
    run_step "real-host verified update rehearsal" \
        python3 common-plugins/scripts/dev_rehearse_verified_updates.py
fi

# Verify no test modified the real default rollup directory or real launcher.
canary_after=$(snapshot_rollup_dir)
run_step "default rollup dir canary untouched" sh -c '[ "$1" = "$2" ]' _ "$canary_before" "$canary_after"
launcher_canary_after=$(snapshot_launchers)
run_step "token-usage-ctl launcher canary untouched" sh -c '[ "$1" = "$2" ]' _ "$launcher_canary_before" "$launcher_canary_after"

# Whitespace errors in everything not yet pushed, committed or not.
if git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' >/dev/null 2>&1; then
    run_step "git diff --check (since upstream)" git diff --check '@{upstream}'
else
    run_step "git diff --check (since HEAD)" git diff --check HEAD
fi

echo
if [ ${#skipped_steps[@]} -gt 0 ]; then
    echo "Skipped steps:"
    printf '  %s\n' "${skipped_steps[@]}"
fi
if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED (${#failed[@]}):"
    printf '  %s\n' "${failed[@]}"
    exit 1
fi
echo "All checks passed."
