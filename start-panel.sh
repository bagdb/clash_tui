#!/usr/bin/env bash
# 启动面板（前台运行，Ctrl+C 停面板；已启动的内核不受影响）。
# 需要 TUN 时用: sudo ./start-panel.sh
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"
base="${CLASH_DIR:-.}"
[[ -x "$base/clash" && -s "$base/panel.token" ]] || { echo "尚未安装，先运行 ./setup.sh（离线，只用预置组件）" >&2; exit 1; }
exec python3 ./panel.py
