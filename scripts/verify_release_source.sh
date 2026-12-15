#!/usr/bin/env bash
# Run on tag builds only. Recheck after Full and image builds, including on reruns.
set -euo pipefail

repo=zwb2002-yjy/dramaforge-p0
owner_id=184346684
if [[ "$GITHUB_REPOSITORY" != "$repo" || "$GITHUB_ACTOR_ID" != "$owner_id" ||
      "$GITHUB_TRIGGERING_ACTOR" != zwb2002-yjy || "$GITHUB_REF_PROTECTED" != true ||
      ! "$GITHUB_REF" =~ ^refs/tags/v[0-9][0-9A-Za-z.+-]*$ || ! "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo 'Release requires the Owner and a protected version tag.' >&2
  exit 1
fi

checkout=$(git rev-parse --verify HEAD)
tag_commit=$(gh api "repos/$repo/commits/$GITHUB_REF" --jq '.sha')
if [[ "$checkout" != "$GITHUB_SHA" || "$tag_commit" != "$GITHUB_SHA" ]]; then
  echo 'Checkout, tag and release candidate must identify the same commit.' >&2
  exit 1
fi

# The commit association alone does not identify who merged the PR.
number=$(gh api "repos/$repo/commits/$GITHUB_SHA/pulls" --paginate \
  --jq ".[] | select(.merged_at != null and .merge_commit_sha == \"$GITHUB_SHA\") | .number")
if [[ ! "$number" =~ ^[1-9][0-9]*$ ]]; then
  echo 'Expected one merged PR for this exact release commit.' >&2
  exit 1
fi
pr=$(gh api "repos/$repo/pulls/$number" \
  --jq '[.merged, .merged_by.id, .merge_commit_sha, .base.repo.full_name, .base.ref, .head.repo.full_name, .head.ref] | @tsv')
expected=$(printf 'true\t%s\t%s\t%s\tmain\t%s\tdev' "$owner_id" "$GITHUB_SHA" "$repo" "$repo")
if [[ "$pr" != "$expected" ]]; then
  echo 'Expected an Owner merge from dev into main within the release repository.' >&2
  exit 1
fi
echo "Verified release source $GITHUB_SHA from PR #$number."
