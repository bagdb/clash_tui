# Clash/Mihomo 服务器代理（网页面板 + 命令行脚本）

在 Linux 服务器上快速部署 Mihomo/Clash 代理，两种用法任选：

- **网页面板版（推荐）**：日常操作全部在浏览器面板里点按钮完成；内核、Geo 数据等必需组件已预置在仓库里，`setup.sh` 离线安装，不访问 GitHub、不下载任何材料。详见 [README-面板版.md](README-面板版.md)。
- **命令行脚本版**：原有 8 个脚本保留不动，作为无面板时的兜底；`install.sh` 会联网下载内核并拉取订阅。

普通代理不需要 root；TUN 模式需要 root。所有脚本默认围绕当前仓库目录工作，适合直接放在 `~/clash` 下使用。订阅链接、生成配置、面板令牌和运行缓存等本地文件已被 `.gitignore` 忽略，不要提交。

## 快速开始（面板版）

```bash
cd ~/clash
./setup.sh          # 离线安装：解压预置内核、复制预置 Geo 数据、生成面板令牌与默认配置
./start-panel.sh    # 启动面板（需要 TUN 时：sudo ./start-panel.sh）
```

浏览器打开 `setup.sh` 输出的地址（形如 `http://127.0.0.1:9097/?token=...`），在订阅卡片粘贴订阅链接、点「更新订阅」，再点「启动普通代理」或「启动 TUN」即可。也可以用「完全离线导入」粘贴订阅内容，连拉取订阅这一步都不联网。

常用变体：

```bash
./setup.sh --start            # 安装后直接启动面板
sudo ./setup.sh --systemd     # 额外安装 systemd 服务 clash-panel（开机自启，面板以 root 运行，TUN 可直接在面板里开）
```

远程服务器不要把面板裸露到公网，用 SSH 隧道访问：

```bash
ssh -L 9097:127.0.0.1:9097 <服务器>
# 然后在本地浏览器打开 http://127.0.0.1:9097/?token=...
```

面板默认只监听 `127.0.0.1:9097` 并要求令牌（`setup.sh` 首次生成 `panel.token`，600 权限）。可用环境变量覆盖：`CLASH_DIR`（项目目录）、`PANEL_HOST`、`PANEL_PORT`、`PANEL_TOKEN`；监听非本机地址时必须设置令牌，否则拒绝启动。

### 面板里能做什么

| 原来敲命令 | 现在面板操作 |
| --- | --- |
| `./install.sh '订阅'` | 订阅卡片粘贴链接 → 点「更新订阅」 |
| `./update-config.sh` | 同上（留空链接 = 用已保存链接更新；更新后自动重启内核生效） |
| 无网导入订阅 | 「完全离线导入」粘贴 YAML / base64 / 节点链接 |
| `./start.sh` / `sudo ./start-tun.sh` | 「启动普通代理」/「启动 TUN」按钮 |
| `./stop.sh` / `./restart.sh` | 「停止」/「重启」按钮 |
| `./status.sh` | 面板顶部状态徽章（运行/模式/PID/内核/配置/Geo） |
| `./select-node.sh` | 节点卡片：按地区筛选、搜索、测速、测速选最快、点击切换 |
| `./clean.sh` | 日志卡片「清理运行文件」（保留预置内核与 Geo，不会删掉开箱组件） |
| — | 运行模式切换（规则/全局/直连）、日志查看 |

订阅格式支持：Clash YAML、base64 订阅，以及 vless / vmess / ss / trojan / hysteria2 节点链接。生成的普通/TUN 双配置统一使用混合端口 `7890`、控制接口 `127.0.0.1:9090`，面板据此接管内核。

### 开箱即用说明

- 预置内核压缩包在仓库根目录（`mihomo-linux-amd64-v1-go120-v1.19.32.gz`，linux/amd64）；GeoIP/GeoSite 预置在 `vendor/` 并含 SHA256 校验，`setup.sh` 安装时会校验。
- 面板 `panel.py` 是纯 Python 3 标准库单文件，前端内嵌、无 CDN、无 pip 依赖；安装只依赖系统自带的 `python3` + `gzip`。
- `setup.sh` 里没有任何下载命令：机器无法访问 GitHub 也能装。唯一联网动作是你在面板里填订阅链接拉取订阅——也可以用粘贴导入绕过。
- 组件清单与维护者更新方法见 [vendor/VENDOR.md](vendor/VENDOR.md)。

## 快速开始（命令行版）

```bash
cd ~/clash
./install.sh '你的订阅链接'
```

安装完成后，普通代理默认监听本机 `7890` 端口：

```bash
export http_proxy=http://127.0.0.1:7890
export https_proxy=http://127.0.0.1:7890
curl -I -x http://127.0.0.1:7890 https://www.google.com
```

只安装和更新配置，不立即启动：

```bash
./install.sh '你的订阅链接' --no-start
```

## 功能概览

| 功能 | 脚本 | 说明 |
| --- | --- | --- |
| 离线安装（面板版） | `setup.sh` | 解压预置内核、复制预置 Geo、生成面板令牌与默认配置；`--start` 安装后启动面板，`--systemd` 安装开机自启服务 |
| 启动面板 | `start-panel.sh` / `panel.py` | 网页面板（默认 `127.0.0.1:9097`）：启停/订阅/选节点/测速/TUN/模式/日志 |
| 一键安装（命令行版） | `install.sh` | 下载 Mihomo 核心、拉取订阅、生成配置并启动 |
| 更新订阅 | `update-config.sh` | 使用已有订阅或新订阅重新生成普通/TUN 配置 |
| 普通代理 | `start.sh` | 启动本机 HTTP/SOCKS 代理 |
| TUN 模式 | `start-tun.sh` | 以 root 启动透明代理/TUN 模式 |
| 停止/重启 | `stop.sh` / `restart.sh` | 管理正在运行的代理进程 |
| 状态查看 | `status.sh` | 查看进程状态和最近日志 |
| 节点选择 | `select-node.sh` | 按国家/地区筛选节点、测速并切换 |
| 清理文件 | `clean.sh` | 停止代理并删除下载、缓存和运行产物（注意：会删预置内核包，见「清理」） |

## 常用命令

| 操作 | 命令 |
| --- | --- |
| 离线安装并启动面板 | `./setup.sh --start` |
| 启动面板 | `./start-panel.sh`（需要 TUN 时 `sudo ./start-panel.sh`） |
| 启动普通代理 | `./start.sh` |
| 停止代理 | `./stop.sh` |
| 重启代理 | `./restart.sh` |
| 查看状态 | `./status.sh` |
| 更新普通/TUN 配置 | `./update-config.sh` |
| 启动 TUN 模式 | `sudo ./start-tun.sh` |
| 测试 TUN 联网 | `curl -I https://www.google.com` |
| 取消当前 shell 代理环境变量 | `unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY` |

如果代理是用 TUN/root 模式启动的，停止时建议使用：

```bash
sudo ./stop.sh
```

## Codex 插件代理

在 VS Code Remote SSH 中使用 Codex 插件时，通常不需要开启 TUN。先启动普通代理（面板点「启动普通代理」或命令行）：

```bash
cd ~/clash
./start.sh
```

然后在 `~/.codex/.env` 中写入代理环境变量：

```env
HTTP_PROXY=http://127.0.0.1:7890
HTTPS_PROXY=http://127.0.0.1:7890
ALL_PROXY=http://127.0.0.1:7890
NO_PROXY=localhost,127.0.0.1
```

保存后重启 Codex 插件或重连 VS Code Remote SSH。这样只有 Codex 进程走本机普通代理，服务器其他流量不会被透明代理接管。

## 更新订阅

面板里更新最省事（见上表）。命令行方式——使用已保存的订阅链接：

```bash
./update-config.sh
./restart.sh
```

`update-config.sh` 会同时生成两份配置：`config.yaml` 用于普通代理，`config-tun.yaml` 用于 TUN 模式。普通启动不会读取 TUN 配置，TUN 启动也不会复用普通配置。

更换订阅链接：

```bash
./update-config.sh '新的订阅链接'
./restart.sh
```

## 节点选择

面板节点卡片可按地区筛选、搜索、测速并点击切换。命令行交互式选择：

```bash
./select-node.sh
```

常见用法：

```bash
./select-node.sh --list
./select-node.sh --country 日本
./select-node.sh --country 日本 --fastest
./select-node.sh --country 美国 --test-only
./select-node.sh --country 日本 --timeout 8000 --concurrency 4
```

参数含义：

| 参数 | 说明 |
| --- | --- |
| `--list` | 只列出可选国家/地区 |
| `--country <地区>` | 指定国家/地区测速或选择 |
| `--fastest` | 自动选择指定地区里延迟最低的节点 |
| `--test-only` | 只测速，不切换节点 |
| `--timeout <毫秒>` | 调整单个节点测速超时 |
| `--concurrency <数量>` | 调整并发测速数量 |

## 清理

日常清理优先用面板日志卡片的「清理运行文件」：它保留预置内核包与 `vendor/` Geo 数据，不会破坏开箱即用。

命令行清理会停止代理并清除下载/运行生成的文件，保留脚本和 README：

```bash
./clean.sh
```

如果代理是用 TUN/root 启动的：

```bash
sudo ./clean.sh
```

不询问确认：

```bash
./clean.sh -y
```

> ⚠️ 注意：`clean.sh` 会删除 `mihomo-*.gz` 预置内核包。删掉后离线安装（`setup.sh`）将无法进行，需重新从仓库取回该文件。日常请用面板清理。

## 项目结构

```text
.
├── README.md                 # 本文件
├── README-面板版.md           # 面板版说明
├── panel.py                  # 网页面板（纯 Python 标准库单文件）
├── setup.sh                  # 离线安装（预置组件，不联网）
├── start-panel.sh            # 启动面板
├── install.sh                # 命令行版一键安装（联网下载内核）
├── update-config.sh          # 更新订阅、生成普通/TUN 双配置
├── start.sh / start-tun.sh   # 启动普通代理 / TUN 模式
├── stop.sh / restart.sh      # 停止 / 重启
├── status.sh                 # 状态与最近日志
├── select-node.sh            # 按地区选节点、测速
├── clean.sh                  # 命令行清理（会删预置内核包，慎用）
├── mihomo-linux-amd64-v1-go120-v1.19.32.gz   # 预置内核（linux/amd64）
├── vendor/                   # 预置 GeoIP/GeoSite + SHA256SUMS + VENDOR.md
└── tests/test_panel.py       # 面板离线逻辑测试
```

运行生成、已被 `.gitignore` 忽略的本地文件：`clash`（内核）、`config.yaml`、`config-tun.yaml`、`subscription.url`、`panel.token`、根目录 `geoip.metadb`/`geosite.dat` 运行副本、`cache.db`、`clash.log`、`clash.pid`。

## 测试

面板离线逻辑测试（订阅解析、配置生成、地区识别、状态结构）：

```bash
python3 -m unittest discover -s tests -v
```
