# 预置组件清单（开箱即用，部署时不联网下载）

所有必需组件都随仓库/交付包一起提供。`setup.sh` 与面板只使用本地文件，
部署机器即使完全无法访问 GitHub 也能安装和运行；唯一需要联网的是用户
自己的订阅链接（也可以在面板里粘贴订阅内容，彻底离线导入）。

| 组件 | 位置 | 说明 |
| --- | --- | --- |
| Mihomo 内核 | 仓库根目录 `mihomo-linux-amd64-v1-go120-v1.19.32.gz`（约 25MB，已有） | linux/amd64。setup.sh 解压为 `./clash` 并校验可运行 |
| GeoIP 数据 | `vendor/geoip.metadb`（8.2MB） | 2026-12-30 预先备好，SHA256 见 `SHA256SUMS` |
| GeoSite 数据 | `vendor/geosite.dat`（4.2MB） | 2026-12-30 预先备好，SHA256 见 `SHA256SUMS` |
| 面板 | `panel.py` | 纯 Python 3 标准库，零 pip 依赖，前端页面内嵌，无 CDN |
| 安装/启动 | `setup.sh` / `start-panel.sh` | 只依赖系统自带 `python3` + `gzip`，脚本内无任何下载命令 |

## 维护者更新预置组件时（在能联网的机器上做，提交进仓库）

1. 内核：把新版 `mihomo-linux-amd64-*.gz` 放到仓库根目录，删掉旧版；
   如需支持 arm64，再放一份 `mihomo-linux-arm64-*.gz`（setup.sh 按文件名匹配，
   当前默认取第一个非 compatible 包，多架构共存时请按目标机器删掉不用的那份）。
2. Geo 数据：替换 `vendor/geoip.metadb`、`vendor/geosite.dat` 后重新生成校验和：
   `cd vendor && sha256sum geoip.metadb geosite.dat > SHA256SUMS`
3. 提交时确认 `.gitignore` 没有把 `vendor/` 忽略掉（见仓库根目录 gitignore 补丁说明）。

## 安全说明

- 面板默认只监听 `127.0.0.1:9097`，且需要 `panel.token` 令牌（setup.sh 首次生成，600 权限）。
- 远程使用走 SSH 隧道转发 9097，不要把面板端口直接暴露到公网。
- 订阅链接与生成的配置含节点凭据，文件权限均为 600，且已被 `.gitignore` 忽略，不要提交。
