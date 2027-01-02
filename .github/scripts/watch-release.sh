#!/usr/bin/env bash
# Watch an existing release or rehearsal. Never dispatch or approve a deployment.
set -euo pipefail

run=${1:-}
if [[ -z $run ]]; then run=$(python -m devtools.release_run); fi
run=${run%$'\r'}
if [[ $run =~ ^(https://github\.com/iva2k/site-hosting/actions/runs/)?([0-9]+)$ ]]; then
  id=${BASH_REMATCH[2]}
else
  echo "Missing run URL or ID. Check Actions and resume with ./poe release-watch RUN_ID." >&2
  echo "Do not dispatch again. https://github.com/iva2k/site-hosting/actions/workflows/ci.yml" >&2
  exit 2
fi

previous=
while :; do
  state=$(gh run view "$id" --json status,conclusion,url,jobs --jq '
    [.status, .conclusion, .url, ([.jobs[] | select(.status == "in_progress") | .name] | join(", "))] | join("|")')
  IFS='|' read -r status conclusion url jobs <<<"${state%$'\r'}"
  if [[ $status == waiting ]]; then state=waiting; fi
  if [[ $state != "$previous" ]]; then
    case $status in
      waiting)
        environment=$(gh api "repos/{owner}/{repo}/actions/runs/$id/pending_deployments" --jq '.[].environment.name' || true)
        echo "Approval needed. Review the commits and SHA256SUMS in the run summary."
        echo "Open Review deployments, select ${environment:-the pending environment}, then choose Approve and deploy."
        ;;
      completed) echo "CI finished with $conclusion" ;;
      *) echo "CI $status${jobs:+ - $jobs}" ;;
    esac
    # Leave the clickable URL immediately above the cursor throughout the wait.
    echo "$url"
    previous=$state
  fi
  if [[ $status == completed ]]; then
    [[ $conclusion == success ]]
    exit
  fi
  sleep 5
done
