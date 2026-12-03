#!/usr/bin/env bash
# Usage: scripts/tag-release.sh <merge-commit-sha> [--dry-run]
# Tags the reviewed release merge commit and pushes the tag, which starts
# .github/workflows/release.yml (PyPI + GitHub Release). The commit must be
# on origin/main. Safe to rerun: an existing tag on the same commit is a no-op.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

[ $# -ge 1 ] || { echo "usage: $0 <merge-commit-sha> [--dry-run]" >&2; exit 2; }
dry_run=${2:-}

git fetch -q origin main --tags
commit=$(git rev-parse --verify "$1^{commit}")
git merge-base --is-ancestor "$commit" origin/main || { echo "$commit is not on origin/main" >&2; exit 1; }
version=$(git show "$commit:pyproject.toml" | sed -n 's/^version = "\(.*\)"/\1/p')
init_version=$(git show "$commit:src/statemachine_engine/__init__.py" | sed -n 's/^__version__ = "\(.*\)"/\1/p')
[ -n "$version" ] || { echo "no version in pyproject.toml" >&2; exit 1; }
[ "$version" = "$init_version" ] || { echo "version mismatch: pyproject $version, __init__ $init_version" >&2; exit 1; }

tag="v$version"
if existing=$(git rev-parse -q --verify "refs/tags/$tag^{commit}"); then
  [ "$existing" = "$commit" ] || { echo "$tag already points at $existing, not $commit" >&2; exit 1; }
  echo "$tag already at $commit"
elif [ "$dry_run" = "--dry-run" ]; then
  echo "dry run: would tag $tag at $commit and push"
  exit 0
else
  git tag -a "$tag" -m "Release $tag" "$commit"
  echo "tagged $tag at $commit"
fi
[ "$dry_run" = "--dry-run" ] && { echo "dry run: not pushed"; exit 0; }
git push origin "refs/tags/$tag"
