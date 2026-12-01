#!/bin/bash
# Builds st_listen (universal), the speech-to-text helper of the Claude tab (core/voice.py).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
out="${1:-$here/../../../build/tools/st_listen}"
mkdir -p "$(dirname "$out")"
clang -fobjc-arc -O2 -mmacosx-version-min=12.0 -arch arm64 -arch x86_64 \
      -framework Foundation -framework Speech -framework AVFoundation \
      -o "$out" "$here/st_listen.m"
codesign --force --sign - "$out" 2>/dev/null || true
echo "built $out"
