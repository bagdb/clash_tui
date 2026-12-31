#!/usr/bin/env bash
# 开箱即用离线安装：只使用项目目录里预置的组件，绝不联网下载。
# 预置组件（随仓库/压缩包一起交付，见 vendor/VENDOR.md）：
#   mihomo-linux-amd64-*.gz   内核压缩包（项目根目录或 vendor/）
#   vendor/geoip.metadb       GeoIP 数据
#   vendor/geosite.dat        GeoSite 数据
#   panel.py                  面板（纯 Python 标准库，无需 pip）
# 用法:
#   ./setup.sh              安装内核+Geo+生成面板令牌+默认配置
#   ./setup.sh --start      安装后直接启动面板
#   ./setup.sh --systemd    额外安装 systemd 服务（需 root，面板开机自启）
#   ./setup.sh --shell-only  仅安装或更新当前用户的 Bash 函数
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"
START_PANEL=0
INSTALL_SYSTEMD=0
SHELL_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --shell-only) SHELL_ONLY=1 ;;
    --start) START_PANEL=1 ;;
    --systemd) INSTALL_SYSTEMD=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg（支持 --start / --systemd / --shell-only）" >&2; exit 1 ;;
  esac
done

fail() { echo "✗ $*" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "未找到 python3（面板与配置处理需要它，系统自带即可，无需 pip 装包）"
install_shell_integration() {
  python3 - "$PROJECT_DIR/tui.sh" <<'PY'
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile

rc = (Path.home() / ".bashrc").resolve()
before = rc.read_bytes() if rc.exists() else b""
start = b"# >>> clash_tui shell integration >>>"
end = b"# <<< clash_tui shell integration <<<"
pattern = re.compile(rb"^" + start + rb"\r?\n.*?^" + end + rb"(?:\r?\n|\Z)", re.M | re.S)
blocks = list(pattern.finditer(before))
if any(before.splitlines().count(marker) != len(blocks) for marker in (start, end)):
    sys.exit("~/.bashrc shell 集成标记不完整，请检查")

function = r'''
clash-tui() {
    local clash_tui_status=0 clash_rc_status=0
    %s "$@" || clash_tui_status=$?
    unset http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY
    set --
    source ~/.bashrc || clash_rc_status=$?
    return "$((clash_tui_status ? clash_tui_status : clash_rc_status))"
}
''' % shlex.quote(sys.argv[1])
managed = start + os.fsencode(function) + end + b"\n"
data = before
for block in reversed(blocks):
    replacement = managed if block is blocks[0] else b""
    data = data[:block.start()] + replacement + data[block.end():]
if not blocks:
    if data and not data.endswith(b"\n"):
        data += b"\n"
    data += managed
if data != before:
    with tempfile.NamedTemporaryFile(dir=rc.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            if rc.exists():
                os.fchmod(tmp.fileno(), rc.stat().st_mode & 0o777)
            os.replace(tmp.name, rc)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
PY
  echo '已安装 clash-tui。首次使用或项目移动后，请执行 source ~/.bashrc 或新开 Bash 终端。'
}

if [[ "$SHELL_ONLY" -eq 1 ]]; then
  [[ "$#" -eq 1 ]] || fail "--shell-only 请单独使用"
  install_shell_integration
  exit 0
fi

command -v gzip >/dev/null 2>&1 || fail "未找到 gzip（解压预置内核需要它）"

# 与面板共用端口解析，校验失败时不生成运行文件。
ports="$(python3 -c 'import panel; print(panel.MIXED_PORT, panel.CONTROLLER_PORT)')"
read -r CLASH_MIXED_PORT CLASH_CONTROLLER_PORT <<< "$ports"
export CLASH_MIXED_PORT CLASH_CONTROLLER_PORT
mkdir -p -- "${CLASH_DIR:-.}"
cd -- "${CLASH_DIR:-.}"
export CLASH_DIR="$PWD"

# ---- 1. 内核：只解压本地预置压缩包 ----
if [[ -x ./clash ]]; then
  echo "✓ 内核已存在: ./clash（跳过解压）"
else
  shopt -s nullglob
  archives=("$PROJECT_DIR"/mihomo-linux-*.gz "$PROJECT_DIR"/vendor/mihomo-linux-*.gz)
  shopt -u nullglob
  # 排除 compatible 变体，优先非 compatible
  core_archive=""
  for a in "${archives[@]:-}"; do
    [[ -n "$a" && "$a" != *compatible* ]] && { core_archive="$a"; break; }
  done
  [[ -n "$core_archive" ]] || fail "找不到预置内核压缩包 mihomo-linux-*.gz。
  本项目开箱即用：请确认交付包完整（根目录应有 mihomo-linux-amd64-*.gz），不要改走联网下载。"
  echo "解压预置内核: $core_archive"
  gzip -t -- "$core_archive" || fail "内核压缩包校验失败（文件损坏）: $core_archive"
  tmp_core="$(mktemp ./.clash.new.XXXXXX)"
  trap 'rm -f "$tmp_core"' EXIT
  gzip -dc -- "$core_archive" > "$tmp_core"
  chmod +x "$tmp_core"
  "$tmp_core" -v >/dev/null 2>&1 || fail "解压出的内核无法运行（架构不匹配？当前机器: $(uname -m)，预置包需与之对应）"
  mv -f "$tmp_core" ./clash
  trap - EXIT
  echo "✓ 内核已安装: $(./clash -v 2>/dev/null | head -n 1)"
fi

# ---- 2. Geo 数据：只从 vendor/ 复制预置文件 ----
for geo in geoip.metadb geosite.dat; do
  if [[ -s "./$geo" ]]; then
    echo "✓ $geo 已就位"
  elif [[ -s "$PROJECT_DIR/vendor/$geo" ]]; then
    cp "$PROJECT_DIR/vendor/$geo" "./$geo"
    echo "✓ $geo 已从 vendor/ 预置组件复制"
  else
    fail "缺少预置组件 vendor/$geo。交付包不完整，请补齐 vendor/ 后重试（不会联网下载）。"
  fi
done
if [[ -f "$PROJECT_DIR/vendor/SHA256SUMS" ]] && command -v sha256sum >/dev/null 2>&1; then
  (cd "$PROJECT_DIR/vendor" && sha256sum -c SHA256SUMS >/dev/null) \
    && echo "✓ vendor/ 组件 SHA256 校验通过" \
    || fail "vendor/ 组件 SHA256 校验失败，文件可能损坏或被替换"
fi

# ---- 3. 面板令牌（首次生成，600 权限）----
if [[ ! -s ./panel.token ]]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > ./panel.token
  chmod 600 ./panel.token
  echo "✓ 已生成面板访问令牌 panel.token"
fi

# ---- 4. 默认配置（无订阅时也能先启动面板/内核，之后在面板里填订阅）----
if [[ ! -s ./config.yaml ]]; then
  cat > ./config.yaml <<YAML
mixed-port: $CLASH_MIXED_PORT
allow-lan: false
bind-address: 127.0.0.1
mode: rule
log-level: info
external-controller: 127.0.0.1:$CLASH_CONTROLLER_PORT
proxies: []
proxy-groups:
  - name: "🚀 节点选择"
    type: select
    proxies: [DIRECT]
rules:
  - GEOIP,CN,DIRECT
  - MATCH,DIRECT
YAML
  chmod 600 ./config.yaml
  echo "✓ 已生成默认 config.yaml（直连占位，在面板里更新订阅后自动替换）"
fi
if [[ ! -s ./config-tun.yaml ]]; then
  cp ./config.yaml ./config-tun.yaml
  cat >> ./config-tun.yaml <<'YAML'
tun:
  enable: true
  stack: mixed
  auto-route: true
  auto-detect-interface: true
  strict-route: false
  dns-hijack:
    - any:53
YAML
  chmod 600 ./config-tun.yaml
  echo "✓ 已生成默认 config-tun.yaml"
fi

# ---- 5. 可选：systemd 服务 ----
if [[ "$INSTALL_SYSTEMD" -eq 1 ]]; then
  [[ "$(id -u)" -eq 0 ]] || fail "--systemd 需要 root：sudo ./setup.sh --systemd"
  cat > /etc/systemd/system/clash-panel.service <<UNIT
[Unit]
Description=Clash/Mihomo panel
After=network.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
Environment="CLASH_DIR=$CLASH_DIR"
Environment=CLASH_MIXED_PORT=$CLASH_MIXED_PORT
Environment=CLASH_CONTROLLER_PORT=$CLASH_CONTROLLER_PORT
ExecStart=$(command -v python3) $PROJECT_DIR/panel.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now clash-panel.service
  echo "✓ systemd 服务 clash-panel 已启用（面板以 root 运行，可直接开 TUN）"
fi

install_shell_integration

TOKEN="$(cat ./panel.token)"
echo
echo "安装完成（全程离线，未访问任何下载站点）。"
echo "目标代理端口: $CLASH_MIXED_PORT，控制接口: 127.0.0.1:$CLASH_CONTROLLER_PORT（已有配置不会覆盖）"
printf '启动面板: CLASH_DIR=%q CLASH_MIXED_PORT=%s CLASH_CONTROLLER_PORT=%s ./start-panel.sh\n' "$CLASH_DIR" "$CLASH_MIXED_PORT" "$CLASH_CONTROLLER_PORT"
echo "面板地址:  http://127.0.0.1:9097/?token=$TOKEN"
echo "之后所有操作（启停/订阅/选节点/测速/TUN/日志）都在面板里点按钮完成。"
echo "远程访问建议走 SSH 隧道: ssh -L 9097:127.0.0.1:9097 <服务器>，不要把面板裸露到公网。"

if [[ "$START_PANEL" -eq 1 ]]; then
  exec "$PROJECT_DIR/start-panel.sh"
fi
