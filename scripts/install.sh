#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${YAYA_BIN_DIR:-$HOME/bin}"

mkdir -p "$BIN_DIR"
chmod +x "$ROOT/yaya.py" "$ROOT/mcp_server.py" "$ROOT/scripts/build_ax.sh" "$ROOT/scripts/install.sh"

if [[ ! -x "$ROOT/bin/yaya-ax" ]]; then
  "$ROOT/scripts/build_ax.sh"
fi

ln -sf "$ROOT/yaya.py" "$BIN_DIR/yaya"
ln -sf "$ROOT/bin/yaya-ax" "$BIN_DIR/yaya-ax"
ln -sf "$ROOT/yaya.py" "$BIN_DIR/yabai-wm"

echo "Installed symlinks in $BIN_DIR: yaya, yaya-ax, yabai-wm (compat alias)"
