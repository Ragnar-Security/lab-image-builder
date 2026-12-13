#!/usr/bin/env bash
# Decide whether a CI job runs its tests ("full=true") or only reports
# ("full=false", a change that touches only documentation).
#
# Inputs (environment): EVENT (pull_request or push), PR_BASE (the pull
# request's base commit), PUSH_BEFORE (the commit before a push). Output:
# "full=true" or "full=false" appended to $GITHUB_OUTPUT, and the reason on
# stdout. The workflow runs the tests unless the output is exactly "false".
#
# Anything this script cannot prove is documentation-only runs the full job:
# an unknown event, a base it cannot verify, a diff that fails, an empty
# diff, or any changed entry that is not an ordinary file on a documentation
# path.
set -euo pipefail

decide() {
    echo "full=$1" >> "${GITHUB_OUTPUT:?GITHUB_OUTPUT is not set}"
    echo "Scope: full=$1 ($2)"
    exit 0
}

zero=0000000000000000000000000000000000000000

case "${EVENT:-}" in
    pull_request)
        # A pull_request run checks out GitHub's merge of the head into the
        # base. Compare against that merge's first parent, and only if it is
        # the base the event names; anything else runs the full job.
        if ! first_parent="$(git rev-parse --verify --quiet 'HEAD^1')"; then
            decide true "the checkout has no first parent"
        fi
        if ! git rev-parse --verify --quiet 'HEAD^2' > /dev/null; then
            decide true "the checkout is not a merge of the pull request"
        fi
        if [ "$first_parent" != "${PR_BASE:-}" ]; then
            decide true "the merge's first parent is not the pull request's base"
        fi
        base="$first_parent"
        ;;
    push)
        base="${PUSH_BEFORE:-}"
        if [ -z "$base" ] || [ "$base" = "$zero" ]; then
            decide true "no base commit to compare against"
        fi
        ;;
    *)
        decide true "event '${EVENT:-}' is not classified"
        ;;
esac

# The raw diff gives both file modes, so a symbolic link, an executable or a
# submodule on a documentation path still runs the full job. Renames are
# listed as a deletion plus an addition, so both paths are classified. NUL
# separators keep unusual file names intact.
changed="$(mktemp)"
if ! git diff --raw -z --no-renames --no-abbrev "$base" HEAD > "$changed"; then
    decide true "git diff against $base failed"
fi

if [ ! -s "$changed" ]; then
    decide true "the diff against $base is empty"
fi

count=0
while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
    count=$((count + 1))
    # meta is ":<old mode> <new mode> <old sha> <new sha> <status>".
    read -r old_mode new_mode _ <<< "${meta#:}"
    for mode in "$old_mode" "$new_mode"; do
        case "$mode" in
            000000 | 100644)
                ;;
            *)
                decide true "$path has mode $mode, not an ordinary file"
                ;;
        esac
    done
    case "$path" in
        *.md | docs/* | LICENSE)
            ;;
        *)
            decide true "$path is not documentation"
            ;;
    esac
done < "$changed"

decide false "all $count changed paths are ordinary documentation files"
