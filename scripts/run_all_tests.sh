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
# Usage: scripts/run_all_tests.sh [--allow-missing-node]

set -u

allow_missing_node=0
for arg in "$@"; do
    case "$arg" in
        --allow-missing-node) allow_missing_node=1 ;;
        -h|--help)
            sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root" || exit 1

variants="agy-plugins/token-usage claude-plugins/token-usage codex-plugins/token-usage"
shared_files="scripts/self_update.py scripts/cost_attribution.py tests/test_self_update.py tests/test_cost_attribution.py"

logdir=$(mktemp -d "${TMPDIR:-/tmp}/run-all-tests.XXXXXX")
trap 'rm -rf "$logdir"' EXIT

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

run_step "model catalog sync check" python3 scripts/sync_model_catalog.py --check
run_step "repository script tests" python3 -m unittest discover -v -s scripts/tests

for v in $variants; do
    run_step "$v tests" sh -c "cd '$v' && python3 -m unittest discover -v -s tests"
done

for f in $shared_files; do
    run_step "shared file identical: $f" sh -c \
        "cmp agy-plugins/token-usage/$f claude-plugins/token-usage/$f && cmp agy-plugins/token-usage/$f codex-plugins/token-usage/$f"
done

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
