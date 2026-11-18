#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 || ! -f "$1" || ! -r "$1" || ! -s "$1" ]]; then
    echo 'Usage: scripts/privacy_gate.sh UNTRACKED_DENY_LIST' >&2
    exit 2
fi
deny_dir=$(cd -- "$(dirname -- "$1")" && pwd -P)
deny_list="$deny_dir/$(basename -- "$1")"
repo=$(git -C "$(dirname -- "$0")" rev-parse --show-toplevel)
cd -- "$repo"

if git ls-files --error-unmatch -- "$deny_list" >/dev/null 2>&1; then
    echo 'The deny-list must be untracked.' >&2
    exit 2
fi
if grep -q '^[[:space:]]*$' "$deny_list"; then
    echo 'The deny-list must contain one nonblank literal per line.' >&2
    exit 2
fi

status=0
check_deny_list() {
    local location=$1
    shift
    local result=0
    "$@" >/dev/null || result=$?
    case "$result" in
        0) echo "Deny-list match in $location." >&2; status=1 ;;
        1) ;;
        *) echo "Deny-list scan failed in $location." >&2; status=1 ;;
    esac
}

scan_history() {
    local -a result
    git log --all --root --full-history --diff-merges=separate --text -p --no-ext-diff |
        grep -aFi -f "$deny_list"
    result=("${PIPESTATUS[@]}")
    if [[ ${result[0]} -ne 0 ]]; then
        return 2
    fi
    return "${result[1]}"
}

check_deny_list 'tracked paths' bash -o pipefail -c 'git ls-files | grep -Fi -f "$1"' bash "$deny_list"
check_deny_list 'tracked working files' git grep -a -Fi -f "$deny_list" --
check_deny_list 'staged files' git grep --cached -a -Fi -f "$deny_list" --
check_deny_list 'local history' scan_history

if command -v gitleaks >/dev/null 2>&1; then
    scan=$(mktemp -d "${TMPDIR:-/tmp}/jobhunt-privacy.XXXXXXXX")
    trap 'rm -rf -- "$scan"' EXIT
    mkdir "$scan/tree"
    if ! git ls-files -z | tar -cf "$scan/tree.tar" --null -T - ||
       ! tar -xf "$scan/tree.tar" -C "$scan/tree"; then
        echo 'Could not export tracked files for Gitleaks.' >&2
        status=1
    elif ! gitleaks dir --no-banner --redact "$scan/tree" >/dev/null 2>&1; then
        echo 'Gitleaks failed on tracked files.' >&2
        status=1
    fi
    if ! gitleaks git --no-banner --redact --log-opts=--all . >/dev/null 2>&1 ||
       ! gitleaks git --no-banner --redact --staged . >/dev/null 2>&1; then
        echo 'Gitleaks failed on local history or staged files.' >&2
        status=1
    fi
else
    echo 'Gitleaks unavailable. Ran the deny-list scan.' >&2
fi

if [[ $status -eq 0 ]]; then
    echo 'Privacy gate passed.'
fi
exit "$status"
