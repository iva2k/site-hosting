#!/usr/bin/env bash
# Test against a new, local remote. Never contact the project remote.
set -euo pipefail
release=$PWD/.github/scripts/release.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
export GIT_ALLOW_PROTOCOL=file GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init -q --bare -b main "$tmp/remote"
git init -q -b main "$tmp/work"
cd "$tmp/work"
git config user.email test@example.test
git config user.name Test
git config core.autocrlf false
git remote add origin ../remote
git commit -qm Original --allow-empty
old=$(git rev-parse HEAD)
git tag v0.9.0
git tag -a v1 -m Initial
git push -q origin main refs/tags/v1
tag=$(git ls-remote --exit-code --refs origin refs/tags/v1)
export OLD_V1=${tag%%[[:space:]]*}
[[ $OLD_V1 != "$old" ]]

mkdir -p .github/actions/deploy .github/workflows
touch .github/actions/deploy/action.yml .github/workflows/{check-site,deploy-rsync}.yml
echo 'version = "1.0.0"' > pyproject.toml
git add .
git commit -qm Rehearsal
passed=$(git rev-parse HEAD)
git commit -qm Candidate --allow-empty
candidate=$(git rev-parse HEAD)
git push -q origin main

mkdir dist bin
artifacts() {
  (cd dist && touch "iva2k_site_hosting-$1-py3-none-any.whl" "iva2k_site_hosting-$1.tar.gz" &&
    sha256sum "iva2k_site_hosting-$1-py3-none-any.whl" "iva2k_site_hosting-$1.tar.gz" > SHA256SUMS)
}
artifacts 1.0.0
cat >bin/python3 <<'SH'
#!/usr/bin/env bash
set -eu
[[ $1 == devtools/release_assets.py ]]
if [[ -f fail-assets ]]; then echo "upload failed"; exit 1; fi
touch "draft-$2"
SH
cat >bin/gh <<'SH'
#!/usr/bin/env bash
set -eu
case "$1 $2" in
  'release view') if [[ -f "published-$3" ]]; then echo false; else echo true; fi ;;
  'release edit')
    [[ $4 == --draft=false && -f "draft-$3" ]]
    if [[ -f fail-release ]]; then echo "publish failed"; exit 1; fi
    touch "published-$3" ;;
  *) exit 1 ;;
esac
SH
chmod +x bin/gh bin/python3
export PATH="$PWD/bin:$PATH"
export GITHUB_SHA=$candidate GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=push
export GITHUB_REPOSITORY=iva2k/site-hosting VERIFIED_SHA=$passed GITHUB_STEP_SUMMARY=$tmp/summary GITHUB_OUTPUT=$tmp/output
remote() { git --git-dir=../remote "$@"; }
expect_failure() {
  local message=$1 phase=${2:-plan} expected=${3:-$OLD_V1}
  : > "$GITHUB_STEP_SUMMARY"
  if bash "$release" "$phase" > "$tmp/log" 2>&1; then
    echo "Unexpected success for $message" >&2
    exit 1
  fi
  grep -Fq "$message" "$tmp/log" || { cat "$tmp/log" >&2; exit 1; }
  [[ $(remote rev-parse refs/tags/v1) == "$expected" ]]
}

GITHUB_EVENT_NAME=pull_request expect_failure 'manual run'
GITHUB_REF=refs/heads/other expect_failure 'manual run'
GITHUB_REPOSITORY=example/fork expect_failure 'manual run'
VERIFIED_SHA=main expect_failure 'full commit SHA'
VERIFIED_SHA=$old expect_failure 'Repeat [#019]'
VERIFIED_SHA='' expect_failure 'Cannot fetch the rehearsal commit'
remote update-ref refs/heads/main "$passed"
expect_failure 'main moved'
remote update-ref refs/heads/main "$candidate"
remote update-ref refs/tags/v1 "$passed"
expect_failure 'v1 moved' plan "$passed"
remote update-ref refs/tags/v1 "$OLD_V1"

# An ordinary push with an existing version tag needs no approval.
remote update-ref refs/tags/v1.0.0 "$old"
bash "$release" plan
grep -Fxq requested=false "$GITHUB_OUTPUT"
GITHUB_EVENT_NAME=workflow_dispatch expect_failure 'already exists'
remote update-ref -d refs/tags/v1.0.0
: > "$GITHUB_STEP_SUMMARY"
bash "$release" plan
grep -Fxq requested=true "$GITHUB_OUTPUT"
for word in "$old" "$passed" "$candidate" v1.0.0 Candidate SHA256SUMS; do
  grep -Fq "$word" "$GITHUB_STEP_SUMMARY"
done
if remote show-ref --verify --quiet refs/tags/v1.0.0; then exit 1; fi

# A tag failure is retryable. A repeated tag must match the tested commit.
hook=../remote/hooks/pre-receive
printf '#!/bin/sh\nexit 1\n' > "$hook"
chmod +x "$hook"
expect_failure 'Git rejected' tag
rm "$hook"
bash "$release" tag
bash "$release" tag
[[ $(remote rev-parse refs/tags/v1.0.0) == "$candidate" ]]
[[ $(remote rev-parse refs/tags/v1) == "$OLD_V1" ]]
echo changed >>dist/iva2k_site_hosting-1.0.0.tar.gz
expect_failure 'Artifacts differ' publish
: >dist/iva2k_site_hosting-1.0.0.tar.gz
bash "$release" publish
# An interrupted package verification cannot advance v1. Finish runs only after both checks.
echo changed >>dist/iva2k_site_hosting-1.0.0.tar.gz
expect_failure 'Artifacts differ' finish
: >dist/iva2k_site_hosting-1.0.0.tar.gz
touch fail-assets
expect_failure 'upload failed' finish
rm fail-assets

# A rollback before or during the push must win, even after publishing to PyPI.
remote update-ref refs/tags/v1 "$passed"
expect_failure 'v1 moved' finish "$passed"
remote update-ref refs/tags/v1 "$OLD_V1"
hook=.git/hooks/pre-push
printf '#!/bin/sh\ngit --git-dir=../remote update-ref refs/tags/v1 %s\n' "$passed" > "$hook"
chmod +x "$hook"
expect_failure 'Git rejected' finish "$passed"
rm "$hook"
remote update-ref refs/tags/v1 "$OLD_V1"
hook=../remote/hooks/post-receive
printf '#!/bin/sh\ngit update-ref refs/tags/v1 %s\n' "$passed" > "$hook"
chmod +x "$hook"
expect_failure 'does not point' finish "$passed"
rm "$hook"
remote update-ref refs/tags/v1 "$OLD_V1"

# If publishing the draft failed after moving v1, resume with the original lease.
touch fail-release
expect_failure 'publish failed' finish "$candidate"
rm fail-release
bash "$release" finish
bash "$release" finish
[[ -f published-v1.0.0 ]]
grep -Fq "Verified remote v1: $candidate" "$GITHUB_STEP_SUMMARY"
OLD_V1=$candidate
VERIFIED_SHA=''
artifacts 1.0.1
echo 'version = "1.0.1"' > pyproject.toml
git commit -qam Followup
GITHUB_SHA=$(git rev-parse HEAD)
git push -q origin main

# Another checkout advances main after the release job checked out the tested SHA.
git init -q -b main ../writer
writer() { git -C ../writer "$@"; }
writer config user.email test@example.test
writer config user.name Test
writer remote add origin ../remote
writer pull -q origin main
echo code > ../writer/code.py
writer add -- code.py
writer commit -qm Code
writer push -q origin main
expect_failure 'main moved'
expect_failure 'main moved' tag
writer revert --no-edit HEAD >/dev/null
writer push -q origin main
expect_failure 'main moved'

# A backlog-only advance is safe. Both tags must still identify the tested build.
remote update-ref refs/heads/main "$GITHUB_SHA"
writer switch -qc backlog "$GITHUB_SHA"
touch ../writer/{TASKS,DONE_TASKS,CHANGELOG}.md
writer add -- TASKS.md DONE_TASKS.md CHANGELOG.md
writer commit -qm Backlog
writer push -q origin HEAD:main
bash "$release" plan
bash "$release" tag
grep -Fq "New main with backlog changes only: $(writer rev-parse HEAD)" "$GITHUB_STEP_SUMMARY"
# After approval, keep publishing the tested version across a later code merge.
remote update-ref refs/heads/main "$candidate"
expect_failure 'no longer on main' publish
expect_failure 'no longer on main' finish
remote update-ref refs/heads/main "$(writer rev-parse HEAD)"
writer switch -qc patch
echo fix > ../writer/code.py
writer add -- code.py
writer commit -qm Fix
writer switch -q backlog
writer merge -q --no-ff -m 'Merge fix' patch
writer push -q origin HEAD:main
bash "$release" publish
bash "$release" finish
[[ $(remote rev-parse refs/tags/v1) == "$GITHUB_SHA" ]]
[[ $(remote rev-parse refs/tags/v1.0.1) == "$GITHUB_SHA" ]]
# A newer release wins even though the older commit is still on main.
newer=$(writer rev-parse HEAD)
remote update-ref refs/tags/v1 "$newer"
expect_failure 'v1 moved' finish "$newer"
# The watcher keeps the approval link visible until the exact dispatched run resumes.
watcher=${release%/*}/watch-release.sh
export url=https://github.com/iva2k/site-hosting/actions/runs/12345
cat >bin/gh <<'SH'
#!/usr/bin/env bash
set -eu
case "$1 $2" in
  'run view')
    [[ $3 == 12345 ]]
    read -r state <states
    sed -i '1d' states
    echo "$state|$url|"
    ;;
  'api repos/{owner}/{repo}/actions/runs/12345/pending_deployments') echo release ;;
  *) exit 1 ;;
esac
SH
# Capture the last line at each poll, including two consecutive waits.
printf '#!/bin/sh\ntail -n1 output >>last\n' >bin/sleep
chmod +x bin/gh bin/sleep
printf '%s\n' 'in_progress|' 'waiting|' 'waiting|' 'completed|success' >states
bash "$watcher" "$url" >output
grep -Fq 'Review deployments, select release' output
[[ $(grep -c 'Approval needed' output) == 1 ]]
[[ $(grep -Fxc "$url" last) == 3 ]]
printf '%s\n' 'completed|cancelled' >states
if bash "$watcher" 12345 >output; then exit 1; fi
grep -Fq 'cancelled' output
printf '#!/bin/sh\necho 12345\n' >bin/python
chmod +x bin/python
printf '%s\n' 'completed|success' >states
bash "$watcher" >output
grep -Fq 'CI finished with success' output
if bash "$watcher" "invalid" 2>output; then exit 1; fi
grep -Fq 'Do not dispatch again' output
echo "Release checks passed"
