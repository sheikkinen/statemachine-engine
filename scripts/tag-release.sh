#!/usr/bin/env bash
# Tag the merged release commit on origin/main and push the tag, which
# starts .github/workflows/release.yml (PyPI + GitHub Release).
# Safe to rerun: an existing tag on the same commit is a no-op.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

git fetch -q origin main --tags
commit=$(git rev-parse origin/main)
version=$(git show "$commit:pyproject.toml" | sed -n 's/^version = "\(.*\)"/\1/p')
init_version=$(git show "$commit:src/statemachine_engine/__init__.py" | sed -n 's/^__version__ = "\(.*\)"/\1/p')
[ -n "$version" ] || { echo "no version in pyproject.toml" >&2; exit 1; }
[ "$version" = "$init_version" ] || { echo "version mismatch: pyproject $version, __init__ $init_version" >&2; exit 1; }

tag="v$version"
if existing=$(git rev-parse -q --verify "refs/tags/$tag^{commit}"); then
  [ "$existing" = "$commit" ] || { echo "$tag already points at $existing, not origin/main $commit" >&2; exit 1; }
  echo "$tag already at $commit"
elif [ "${1:-}" = "--dry-run" ]; then
  echo "dry run: would tag $tag at $commit and push"
  exit 0
else
  git tag -a "$tag" -m "Release $tag" "$commit"
  echo "tagged $tag at $commit"
fi
[ "${1:-}" = "--dry-run" ] && { echo "dry run: not pushed"; exit 0; }
git push origin "refs/tags/$tag"
