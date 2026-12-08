#!/usr/bin/env bash
# Publish the current Forgejo origin/main tree to public GitHub (remote 'github')
# without the private .forgejo/ directory, stacking one clean commit per video on github/main.
#
# Usage:
#   .forgejo/publish-to-github.sh <tag> "<commit message>" [--push]
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <tag> \"<commit message>\" [--push]" >&2
  exit 1
fi

TAG="$1"
MSG="$2"
DO_PUSH="${3:-}"

git fetch origin main
git fetch github main

TMP_INDEX="$(mktemp)"
trap 'rm -f "$TMP_INDEX"' EXIT

GIT_INDEX_FILE="$TMP_INDEX" git read-tree origin/main
GIT_INDEX_FILE="$TMP_INDEX" git rm -r --cached --ignore-unmatch .forgejo >/dev/null
PUB_TREE="$(GIT_INDEX_FILE="$TMP_INDEX" git write-tree)"

if git diff --quiet github/main "$PUB_TREE"; then
  echo "Public tree matches github/main — nothing to publish."
  exit 0
fi

PUB_SHA="$(git commit-tree "$PUB_TREE" -p github/main -m "$MSG")"
echo "Prepared public commit $PUB_SHA (parent $(git rev-parse --short github/main), tag $TAG)"
git diff --stat github/main "$PUB_SHA"

if [ "$DO_PUSH" = "--push" ]; then
  git tag -f "$TAG" "$PUB_SHA"
  git push github "${PUB_SHA}:refs/heads/main" "refs/tags/${TAG}"
  echo "Published $PUB_SHA and tag $TAG to github."
else
  echo "Dry run complete. Re-run with --push to publish to github."
fi
