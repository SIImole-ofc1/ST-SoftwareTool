#!/usr/bin/env bash
# Build a clean Cloudflare Pages publish folder (website only).
# Used by the Cloudflare Pages Git build (project: stsoftwaretoolofc).
# Never copies the Python app, installers, or tools.
#
# For fast loading, scripts and the stylesheet are
#   1. minified with esbuild (local node_modules, or npx on Cloudflare, which skips npm install;
#      without esbuild they are published as they are), keeping each file's credit line, and
#   2. copied to static/<name>.<hash>.<ext>, which the pages then use. _headers lets browsers
#      keep static/ for a year: a changed file gets a new name, so a deploy is still seen at once,
#      and a return visit downloads nothing but the page itself, and
#   3. the stylesheet and perf-mode.js are put inside the pages (scripts/inline-head.mjs).
set -euo pipefail
cd "$(dirname "$0")/.."

ESBUILD_VERSION=0.28.2   # same as in package-lock.json

rm -rf publish
mkdir -p publish

cp index.html style.css _headers publish/
cp ./*.js publish/
cp -r img privacy download publish/
# Only the pictures the site shows. The rest of assets/ belongs to the app (big icons, the
# encrypted special icons), so it is not put online.
mkdir -p publish/assets
cp -r assets/technology-logos publish/assets/
rm -f publish/assets/technology-logos/linux.svg   # shown as img/linux.png (190 KB -> 6 KB)

# Guards: required pages must exist or the deploy is wrong
test -f publish/index.html
test -f publish/privacy/index.html
for js in $(grep -ohE 'src="/?[a-z0-9-]+\.js"' index.html privacy/index.html | sed -E 's/src="\/?//; s/"//' | sort -u); do
  test -f "publish/$js" || { echo "Missing script referenced by HTML: $js"; exit 1; }
done
# Every picture or icon the pages use must be published
for pic in $(grep -ohE '(src|href)="/?(img|assets)/[^"]+"' index.html privacy/index.html | sed -E 's/^(src|href)="\/?//; s/"$//' | sort -u); do
  test -f "publish/$pic" || { echo "Missing picture referenced by HTML: $pic"; exit 1; }
done
# Every picture style.css uses (e.g. the still background of lite mode) must be published
for pic in $(grep -oE 'url\((img|assets)/[^)]+\)' style.css | sed -E 's/^url\(//; s/\)$//' | sort -u); do
  test -f "publish/$pic" || { echo "Missing picture referenced by style.css: $pic"; exit 1; }
done
for logo in $(grep -oE "\['[^']+', '[a-z]+'\]" technology-loop.js | sed -E "s/.*'([a-z]+)'\]/\1/"); do
  test -f "publish/assets/technology-logos/$logo.svg" || [ "$logo" = linux -a -f publish/img/linux.png ] \
    || { echo "Missing technology logo: $logo"; exit 1; }
done

# ── 1. Minify ──────────────────────────────────────────────────────────────────────────
if [ -x node_modules/.bin/esbuild ]; then
  ESBUILD=(node_modules/.bin/esbuild)
else
  ESBUILD=(npx --yes "esbuild@$ESBUILD_VERSION")
fi
if "${ESBUILD[@]}" --version >/dev/null 2>&1; then
  for file in publish/*.js publish/style.css; do
    # Keep the credit for ported components (e.g. "port of the React Bits <DarkVeil /> component")
    credit=$(awk 'NR == 1 && !/^\/\*/ { exit } { print } /\*\// { exit }' "$file" \
      | grep -i -E 'react ?bits' | sed -E 's#^[ /*]+##; s#[ */]+$##' || true)
    "${ESBUILD[@]}" "$file" --minify --log-level=warning --outfile="$file.min"
    { [ -n "$credit" ] && printf '/*! %s */\n' "$credit"; cat "$file.min"; } > "$file"
    rm "$file.min"
  done
  echo "Minified scripts and stylesheet with esbuild $("${ESBUILD[@]}" --version)"
else
  echo "WARNING: esbuild is not available, so scripts and the stylesheet are published unminified"
fi

# ── 2. Fingerprint into static/ ────────────────────────────────────────────────────────
# The stylesheet moves to static/, so its pictures need paths from the site root.
sed -i.bak -E 's#url\((img|assets)/#url(/\1/#g' publish/style.css && rm publish/style.css.bak
hash_of() { { sha256sum "$1" 2>/dev/null || shasum -a 256 "$1"; } | cut -c1-10; }
mkdir -p publish/static
for file in publish/*.js publish/style.css; do
  name=$(basename "$file")
  hashed="${name%.*}.$(hash_of "$file").${name##*.}"
  cp "$file" "publish/static/$hashed"
  pattern=${name//./\\.}
  for page in publish/index.html publish/privacy/index.html; do
    sed -i.bak -E "s#(src|href)=\"/?$pattern\"#\1=\"/static/$hashed\"#g" "$page" && rm "$page.bak"
  done
done
# Every script and stylesheet the pages use must now come from static/
if grep -ohE '(src|href)="/?[a-z0-9-]+\.(js|css)"' publish/index.html publish/privacy/index.html; then
  echo "A script or stylesheet above was not moved to static/"; exit 1
fi
for ref in $(grep -ohE '(src|href)="/static/[^"]+"' publish/index.html publish/privacy/index.html | sed -E 's/^(src|href)="\///; s/"$//' | sort -u); do
  test -s "publish/$ref" || { echo "Missing fingerprinted file: $ref"; exit 1; }
done

# ── 3. Stylesheet and perf-mode.js inside the pages ────────────────────────────────────
# Saves the first visit a round trip before the first paint (scripts/inline-head.mjs also
# adds that one script's hash to the CSP). Without node the pages keep the links.
if command -v node >/dev/null 2>&1; then
  node scripts/inline-head.mjs
else
  echo "WARNING: node is not available, so the stylesheet and perf-mode.js stay separate files"
fi

echo "Publish contents:"
find publish -type f | sort
