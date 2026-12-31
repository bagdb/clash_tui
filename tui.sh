#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
base="${CLASH_DIR:-.}"
if [[ ! -x "$base/clash" || ! -s "$base/config.yaml" || ! -s "$base/config-tun.yaml" ]]; then
    echo "缺少可执行内核或配置，请先运行 ./setup.sh" >&2
    exit 1
fi
exec python3 tui.py "$@"
