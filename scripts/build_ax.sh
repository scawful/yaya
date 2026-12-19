#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$ROOT/bin"

swiftc -O \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework ImageIO \
  -framework Foundation \
  "$ROOT/swift/yaya_ax.swift" \
  -o "$ROOT/bin/yaya-ax"

echo "Built $ROOT/bin/yaya-ax"
