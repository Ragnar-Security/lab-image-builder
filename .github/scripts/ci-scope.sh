#!/usr/bin/env bash
# Decide whether a CI job runs its tests ("full=true") or only reports
# ("full=false", a change that touches only documentation).
#
# Inputs (environment): EVENT (pull_request or push), PR_BASE (the pull
# request's base commit), PUSH_BEFORE (the commit before a push). Output:
# "full=true" or "full=false" appended to $GITHUB_OUTPUT, and the reason on
# stdout.
#
# Anything this script cannot prove is documentation-only runs the full job:
# an unknown event, a missing base, a diff that fails, or an empty diff.
set -euo pipefail

decide() {
    echo "full=$1" >> "${GITHUB_OUTPUT:?GITHUB_OUTPUT is not set}"
    echo "Scope: full=$1 ($2)"
    exit 0
}

zero=0000000000000000000000000000000000000000

case "${EVENT:-}" in
    pull_request)
        base="${PR_BASE:-}"
        ;;
    push)
        base="${PUSH_BEFORE:-}"
        ;;
    *)
        decide true "event '${EVENT:-}' is not classified"
        ;;
esac

if [ -z "$base" ] || [ "$base" = "$zero" ]; then
    decide true "no base commit to compare against"
fi

# Renames are listed as a deletion plus an addition, so both the old and the
# new path are classified. NUL separators keep unusual file names intact.
changed="$(mktemp)"
if ! git diff --name-only -z --no-renames "$base" HEAD > "$changed"; then
    decide true "git diff against $base failed"
fi

if [ ! -s "$changed" ]; then
    decide true "the diff against $base is empty"
fi

count=0
while IFS= read -r -d '' path; do
    count=$((count + 1))
    case "$path" in
        *.md | docs/* | LICENSE)
            ;;
        *)
            decide true "$path is not documentation"
            ;;
    esac
done < "$changed"

decide false "all $count changed paths are documentation"
