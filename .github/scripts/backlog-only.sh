#!/usr/bin/env bash
# Check each commit, including changes later reverted in the same push.
set -euo pipefail
if ! git merge-base --is-ancestor "$1" "$2"; then
  echo "Expected a fast-forward on main. Fetch origin and check the history." >&2
  exit 1
fi
commits=$(git rev-list "$1..$2")
for commit in $commits; do
  paths=$(git diff-tree --no-commit-id --no-renames --name-only -r "$commit^" "$commit")
  while IFS= read -r path; do
    case "$path" in
      TASKS.md|DONE_TASKS.md|CHANGELOG.md|'') ;;
      *) echo "Commit $commit changes $path. Only root backlog files may go directly to main." >&2; exit 1 ;;
    esac
  done <<< "$paths"
done
