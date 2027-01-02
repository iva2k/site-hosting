#!/usr/bin/env bash
# plan has read access. Only tag and finish can write repository contents.
set -euo pipefail
fail() { echo "::error::$*" >&2; exit 1; }

phase=${1:-}
case "$phase" in plan|tag|publish|finish) ;; *) fail "Unknown release phase" ;; esac
[[ ( $GITHUB_EVENT_NAME == workflow_dispatch || $GITHUB_EVENT_NAME == push ) &&
   $GITHUB_REF == refs/heads/main && $GITHUB_REPOSITORY == iva2k/site-hosting ]] ||
  fail "Releases require a push or manual run on main."
[[ $OLD_V1 =~ ^[0-9a-f]{40}$ && $GITHUB_SHA =~ ^[0-9a-f]{40}$ ]] || fail "Missing or invalid release SHA."
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" ]] || fail "Checkout differs from the tested commit."
version=$(sed -n 's/^version = "\([0-9.]*\)"$/\1/p' pyproject.toml)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Invalid package version"
release=v$version
fixed=refs/tags/$release
tag=refs/tags/v1
wheel="iva2k_site_hosting-$version-py3-none-any.whl"
source="iva2k_site_hosting-$version.tar.gz"

check_refs() {
  local refs main live
  refs=$(git ls-remote --refs origin refs/heads/main "$tag" "$fixed")
  existing=$(awk -v ref="$fixed" '$2 == ref {print $1}' <<< "$refs")
  if [[ $phase == plan && $GITHUB_EVENT_NAME == push && -n $existing ]]; then
    echo "requested=false" >> "$GITHUB_OUTPUT"
    echo "$release already tagged. Nothing to release."
    exit 0
  fi
  [[ -z $existing || $existing == "$GITHUB_SHA" ]] || fail "$release already exists at another commit."
  if [[ $phase == publish || $phase == finish ]]; then
    [[ $existing == "$GITHUB_SHA" ]] || fail "Remote $release does not point to the tested commit."
  fi
  live=$(awk -v ref="$tag" '$2 == ref {print $1}' <<< "$refs")
  [[ $live == "$OLD_V1" || ( $phase == finish && $live == "$GITHUB_SHA" ) ]] ||
    fail "v1 moved during the run. Review it before retrying."
  if ! grep -Fxq "$GITHUB_SHA"$'\trefs/heads/main' <<< "$refs"; then
    git fetch --no-tags origin refs/heads/main || fail "Cannot fetch the new main."
    main=$(git rev-parse --verify FETCH_HEAD)
    if [[ $phase == publish || $phase == finish ]]; then
      # The approved fixed tag identifies the build even after a later merge.
      git merge-base --is-ancestor "$GITHUB_SHA" "$main" ||
        fail "The tagged commit is no longer on main."
    else
      bash "$(dirname "$0")/backlog-only.sh" "$GITHUB_SHA" "$main" ||
        fail "main moved during the run. Test the new head."
      echo "- New main with backlog changes only: $main" >> "$GITHUB_STEP_SUMMARY"
    fi
  fi
}

check_refs
(cd dist && [[ $(sha256sum "$wheel" "$source") == "$(cat SHA256SUMS)" ]]) ||
  fail "Artifacts differ from the tested build"

if [[ $phase == plan || $phase == tag ]]; then
  old_commit=$(git rev-parse --verify "$OLD_V1^{commit}") || fail "Cannot resolve the recorded v1 object."
  # Require the cross-repository rehearsal when moving off the original inline
  # workflows. Later releases can request the same comparison with verified_sha.
  passed=${VERIFIED_SHA:-}
  if [[ -z $passed ]] && ! git cat-file -e "$old_commit:.github/actions/deploy/action.yml" 2>/dev/null; then
    passed=20d28ad7ffb16016385cb1b8bc853aca61f9145b
  fi
  if [[ -n $passed ]]; then
    [[ $passed =~ ^[0-9a-f]{40}$ ]] || fail "verified_sha must be a full commit SHA."
    # A tested branch may have been squash-merged or deleted.
    if ! git cat-file -e "$passed^{commit}" 2>/dev/null; then
      git fetch --no-tags origin "$passed" ||
        fail "Cannot fetch the rehearsal commit $passed. Repeat [#019] and provide verified_sha."
    fi
    [[ $(git cat-file -t "$passed") == commit ]] || fail "verified_sha must identify a commit."
    git diff --quiet "$passed" "$GITHUB_SHA" -- .github/workflows/deploy-rsync.yml \
      .github/workflows/check-site.yml .github/actions/ ||
      fail "Workflows or actions differ from $passed. Repeat [#019] and supply the tested verified_sha."
  fi
fi

case "$phase" in
  plan)
    previous=$(git tag --merged HEAD --sort=-version:refname --list 'v[0-9]*.[0-9]*.[0-9]*' |
      awk -v current="$release" '$0 != current && !found {print; found=1}')
    if [[ -z $previous ]]; then
      python3 tests/published.py --check-rehearsal
      previous=$old_commit
    fi
    {
      echo "## Review $release"
      echo
      echo "- Previous commit: $old_commit"
      echo "- Tested commit: $GITHUB_SHA"
      if [[ -n $passed ]]; then echo "- site-hosting commit tested by the dummy site: $passed"; fi
      echo
      echo "Commits since $previous"
      echo
      git log --format='    %h %s' "$previous..$GITHUB_SHA"
      echo
      echo "SHA256SUMS"
      echo
      sed 's/^/    /' dist/SHA256SUMS
    } >> "$GITHUB_STEP_SUMMARY"
    echo "requested=true" >> "$GITHUB_OUTPUT"
    ;;
  tag)
    if [[ -z $existing ]]; then
      git push --force-with-lease="$fixed:" origin "$GITHUB_SHA:$fixed" ||
        fail "Git rejected the version tag. Never replace an existing release tag."
    fi
    actual=$(git ls-remote --exit-code --refs origin "$fixed")
    [[ $actual == "$GITHUB_SHA"$'\t'"$fixed" ]] || fail "Remote $release does not point to the tested commit."
    ;;
  publish)
    echo "Verified $release before publishing."
    ;;
  finish)
    # A failed upload can leave a draft with only some of the assets.
    python3 devtools/release_assets.py "$release"
    check_refs
    git push --force-with-lease="$tag:$OLD_V1" origin "$GITHUB_SHA:$tag" ||
      fail "Git rejected the v1 push. Check the lease before retrying."
    actual=$(git ls-remote --exit-code --refs origin "$tag")
    [[ $actual == "$GITHUB_SHA"$'\t'"$tag" ]] || fail "Remote v1 does not point to the tested commit."
    echo "- Verified remote v1: $GITHUB_SHA" >> "$GITHUB_STEP_SUMMARY"
    if [[ $(gh release view "$release" --json isDraft --jq .isDraft) == true ]]; then
      gh release edit "$release" --draft=false
    fi
    draft=$(gh release view "$release" --json isDraft --jq .isDraft)
    [[ $draft == false ]] || fail "GitHub release is still a draft."
    ;;
esac
