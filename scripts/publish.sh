#!/usr/bin/env bash
# Publish the viewer and its data to the gh-pages branch, for GitHub Pages.
#
#   scripts/publish.sh [remote] [--no-push]     (remote: default origin)
#
# The site is web/ (with web/vendor/), the viewer's data files and a root page redirecting to web/.
# It is built in a temporary folder and committed straight to gh-pages: the working tree, the index
# and the current branch are left alone. Every publish is a single commit with no parent, force-pushed,
# so old data files don't pile up in the repository's history.
# Run it after scripts/vendor.py and the pipelines (a01-a03, and b01-b03 first if used).
set -euo pipefail

cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"

remote=origin push=1
for arg in "$@"; do
  case $arg in
    --no-push) push=0 ;;
    -*) echo "unknown option $arg" >&2; exit 2 ;;
    *) remote=$arg ;;
  esac
done

for f in web/index.html web/vendor data/cell_month.parquet data/taxa.parquet; do
  if [[ ! -e $f ]]; then
    echo "missing $f: run scripts/vendor.py and the pipeline first" >&2
    exit 1
  fi
done

site=$(mktemp -d)
index=$(mktemp -u)
trap 'rm -rf "$site" "$index"' EXIT

cp -a web "$site/web"
mkdir -p "$site/data/ews"
cp data/cell_month.parquet data/taxa.parquet "$site/data/"
for f in region.geojson warnings.json; do
  if [[ -e data/ews/$f ]]; then cp "data/ews/$f" "$site/data/ews/"; fi
done
touch "$site/.nojekyll"  # serve files as they are (Jekyll would drop names starting with _)
cat > "$site/index.html" <<'EOF'
<!DOCTYPE html>
<meta charset="utf-8">
<title>observationobserver</title>
<meta http-equiv="refresh" content="0; url=web/">
<a href="web/">observationobserver</a>
EOF

# Commit the folder as it is, through a throwaway index (-f: ignore .gitignore and global excludes).
gitdir=$(git rev-parse --absolute-git-dir)
tree=$(cd "$site" && export GIT_DIR="$gitdir" GIT_WORK_TREE="$site" GIT_INDEX_FILE="$index" &&
       git add -A -f . && git write-tree)

if [[ $tree == "$(git rev-parse -q --verify 'refs/heads/gh-pages^{tree}' || true)" ]]; then
  echo "gh-pages already holds this site"
else
  snapshot=$(sed -n "s/^snapshot:[[:space:]]*[\"']\{0,1\}\([0-9-]*\).*/\1/p" config.yaml)
  commit=$(git commit-tree "$tree" -m "Publish viewer (GBIF snapshot ${snapshot:-unknown}, from $(git rev-parse --short HEAD))")
  git update-ref refs/heads/gh-pages "$commit"
  echo "gh-pages → $(git rev-parse --short "$commit") ($(du -sh "$site" | cut -f1))"
fi

if (( push )); then
  git push --force "$remote" gh-pages
else
  echo "not pushed: git push --force $remote gh-pages"
fi
