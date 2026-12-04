#!/usr/bin/env bash
# Build a clean Cloudflare Pages publish folder (website only).
# Used by the Cloudflare Pages Git build (project: stsoftwaretoolofc).
# Never copies the Python app, installers, or tools.
set -euo pipefail
cd "$(dirname "$0")/.."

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

echo "Publish contents:"
find publish -type f | sort
