#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$ROOT/bin"

swiftc -O -swift-version 5 \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework CoreText \
  -framework Foundation \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  -framework Vision \
  -framework ScreenCaptureKit \
  "$ROOT/swift/yaya_ax.swift" \
  -o "$ROOT/bin/yaya-ax"

echo "Built $ROOT/bin/yaya-ax"
