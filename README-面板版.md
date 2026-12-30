# Clash/Mihomo 面板版（开箱即用）

在原脚本项目基础上改进：**日常操作全部在网页面板里点按钮完成，不再一个个敲命令；
必需组件全部预置，部署时不访问 GitHub、不下载任何材料。**

## 三步上手

```bash
./setup.sh          # 离线安装：解压预置内核、复制预置 Geo 数据、生成面板令牌
./start-panel.sh    # 启动面板（需要 TUN 时: sudo ./start-panel.sh）
# 浏览器打开 setup.sh 输出的地址: http://127.0.0.1:9097/?token=...
```

远程服务器用 SSH 隧道访问面板：`ssh -L 9097:127.0.0.1:9097 <服务器>`，
然后在本地浏览器打开上面的地址。

开机自启（可选，需 root）：`sudo ./setup.sh --systemd`
（面板以 root 运行，TUN 可直接在面板里开）。

## 面板里能做什么（对应原来的脚本）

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

订阅格式支持：Clash YAML、base64 订阅、vless / vmess / ss / trojan / hysteria2 节点链接。
生成的普通/TUN 双配置统一使用混合端口 7890、控制接口 127.0.0.1:9090，面板据此接管。

## 开箱即用说明

- 内核压缩包已在仓库根目录；GeoIP/GeoSite 已预置在 `vendor/`（含 SHA256 校验）；
  面板是纯 Python 标准库单文件，前端内嵌、无 CDN、无 pip 依赖。
- `setup.sh` 里没有任何下载命令：机器无法访问 GitHub 也能装。
  唯一联网动作是你在面板里填订阅链接拉取订阅——连这一步也可以用粘贴导入绕过。
- 详见 `vendor/VENDOR.md`（组件清单与维护者更新方法）。

## 合并进原仓库需要改动的文件

新增：`panel.py`、`setup.sh`、`start-panel.sh`、`vendor/geoip.metadb`、
`vendor/geosite.dat`、`vendor/SHA256SUMS`、`vendor/VENDOR.md`、`tests/test_panel.py`。
修改：`.gitignore` 追加下面几行（注意原 gitignore 忽略了根目录的
`/geoip.metadb`、`/geosite.dat` 运行副本，不要误伤 `vendor/` 预置件）：

```gitignore
# Panel runtime
/panel.token
# Vendored offline components must stay tracked
!/vendor/geoip.metadb
!/vendor/geosite.dat
```

原有 8 个脚本保留不动，作为无面板时的兜底；但注意原 `clean.sh` 会删除
`mihomo-*.gz` 预置内核包，面板版清理不会——建议日常只用面板清理。
