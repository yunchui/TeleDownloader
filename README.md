<div align="center">

<img src="ICON_256.PNG" alt="Logo" width="80" height="80">

# TeleDownloader

[![Stars](https://img.shields.io/github/stars/XiamengYaro/TelegramDownloader?style=for-the-badge&logo=github&labelColor=444444&color=eac54f)](https://github.com/XiamengYaro/TelegramDownloader/)
[![Release](https://img.shields.io/github/v/release/XiamengYaro/TelegramDownloader?label=release&logo=github&style=for-the-badge)](https://github.com/XiamengYaro/TelegramDownloader/releases)
[![Issues](https://img.shields.io/github/issues/XiamengYaro/TelegramDownloader?style=for-the-badge&label=issues&labelColor=444444&color=1F883D&logo=github)](https://github.com/XiamengYaro/TelegramDownloader/issues)
[![Pull requests](https://img.shields.io/github/issues-pr/XiamengYaro/TelegramDownloader?style=for-the-badge&label=pull%20requests&labelColor=444444&color=1F883D&logo=github)](https://github.com/XiamengYaro/TelegramDownloader/pulls)
[![Downloads](https://img.shields.io/github/downloads/XiamengYaro/TelegramDownloader/total?style=for-the-badge)](https://github.com/XiamengYaro/TelegramDownloader/releases)

[最新版本下载](https://github.com/XiamengYaro/TelegramDownloader/releases/latest) |
[提交问题](https://github.com/XiamengYaro/TelegramDownloader/issues/new/choose)

</div>

`TeleDownloader` 是一个面向 NAS（飞牛 fnOS / Docker）的自托管 Telegram 媒体自动下载与整理工具。把视频或任意文件转发给 Bot，或直接发送受限频道消息链接 / 在 Web 端浏览频道勾选，服务端即可多线程高速拉取，并由 AI 优化命名与自动分类归档；内置液态玻璃（Apple Glass）风格 Web 管理界面。

> **免责声明**：本项目仅供个人下载与整理自己有权获取的内容，请勿用于分发或侵犯他人版权。

## 核心功能

- **多通道下载与 4 GB 突破**
  - **全类型媒体支持**：视频、音乐、图片（含压缩发送）、压缩包、文档等转发即下载，贴纸自动忽略。
  - **Bot + 主号混合接管**：基于 Telethon（MTProto）并行分块高速下载；`≤ 2000 MiB` 走 Bot 账号，`2~4 GB` 大文件自动由已登录个人主号接管下载（Bot 仍负责进度与完成通知）。
  - **受限（禁止转发）频道支持**：支持向 Bot 直接发送 `t.me/...` 消息链接（含私有频道 `t.me/c/...`、话题链接与相册整组），也支持在 Web 端「频道浏览」页面直接查看缩略图、搜索并批量勾选下载。
  - **任务控制与持久化**：支持暂停/恢复（512 KB 对齐断点续传）、取消、去重跳过与容器重启自动恢复未完成任务。
- **AI 整理与媒体库刮削**
  - **AI 优化命名与分类**：优先提取转发/频道消息的标题文字（caption），单次 OpenAI 兼容接口调用同时完成去广告、保留关键信息（如番号/集数）与分类；没有合适分类时 AI 可自动创建新分类（上限 30 个），未配置或失败时平滑回退。
  - **媒体库模式**：可选生成 `.nfo` 元数据与 `poster.jpg` 海报，按「分类/标题 (年份)/」目录组织，直接适配 fnOS 影视 / Jellyfin / Emby；支持保存同名 `.txt` 标题原文与自定义命名模板（`{category}/{title}/{date}`）。
- **Web 管理与热配置**
  - **液态玻璃管理台**：实时仪表盘（速率/进度/队列/已暂停）、文件管理（搜索/筛选/批量删除）、频道浏览（缩略图预览/链接直下）与设置页；支持可选访问密码。
  - **免重启热生效**：`API_ID`、`API_HASH`、`BOT_TOKEN`、白名单、SOCKS5 / MTProxy 代理、LLM 与分类配置均可在 Web 设置页填写并即时生效；主号支持 Web 端**扫码登录**（纯内置 SVG 二维码，无外网依赖）与手机号验证码 + 2FA 登录。

## 部署与运行

### 1. 飞牛 fnOS（`.fpk` 应用包，x86_64）

```bash
# 开发机上打包（需 fnpack，见 https://developer.fnnas.com/docs/cli/fnpack/）
./scripts/build-fpk.sh
# 产物：tele-downloader_0.4.8.fpk
# fnOS 桌面 → 应用中心 → 右上角「设置」→「手动安装应用」→ 选择该 fpk → 跟随向导配置端口与保存目录
```

如开发机有 Docker，也可执行 `./scripts/build-fpk.sh --docker` 生成 `teledownloader-0.4.8-amd64.tar`，在 NAS 上 `docker load -i` 导入后安装 `.fpk`。

### 2. Docker 部署

```bash
docker build -t teledownloader:0.4.8 .
docker run -d --name tele-downloader -p 8080:8080 \
  -e API_ID=... -e API_HASH=... -e BOT_TOKEN=... -e ALLOWED_USER_IDS=... \
  -v "$PWD/downloads:/app/downloads" -v "$PWD/data:/app/data" \
  teledownloader:0.4.8
```

### 3. 本地 Python 运行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # 凭证可留空，启动后在 Web 设置页填写
.venv/bin/python -m src.main
```

启动后打开 `http://127.0.0.1:8080` 进入 Web 管理界面（未配置凭证时自动进入 web-only 模式）。

## 使用说明

1. **基础准备**：在 [my.telegram.org](https://my.telegram.org) 申请 `API_ID` / `API_HASH`，找 `@BotFather` 创建 Bot 获取 `BOT_TOKEN`，给 `@userinfobot` 发消息获取你的数字 ID，填入 Web「设置 → Telegram 连接」并保存。
2. **下载 2~4 GB 大文件 / 受限频道**：在 Web「设置 → 主号接管」使用手机 Telegram **扫码登录**（或手机号验证码登录）主号即可自动启用。
3. **常用 Bot 命令**：

```text
/start           使用说明
/status          查看队列状态
/pause 编号      暂停任务（进度消息上也有内联按钮）
/resume 编号     恢复暂停的任务（断点续传）
/cancel          列出可取消的任务
/cancel 编号     取消对应任务
```

## 配置说明（`.env` 或容器环境变量）

| 变量 | 说明 |
|---|---|
| `API_ID` / `API_HASH` | my.telegram.org 申请的应用凭证（也可 Web 设置页填） |
| `BOT_TOKEN` | `@BotFather` 创建的 Bot Token（也可 Web 设置页填） |
| `ALLOWED_USER_IDS` | 逗号分隔的用户 ID 白名单；**为空时拒绝所有人** |
| `DOWNLOAD_DIR` / `DATA_DIR` | 下载根目录 / 数据库与会话目录（容器内默认 `/app/downloads`、`/app/data`） |
| `MAX_FILE_SIZE_GB` | Bot 单文件上限，默认 `2.0`（2~4 GB 由主号自动接管） |
| `WEB_HOST` / `WEB_PORT` | Web 管理监听地址与端口，默认 `0.0.0.0:8080` |
| `WEB_PASSWORD` | Web 访问密码；为空表示不启用登录（仅建议内网使用） |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | OpenAI 兼容接口；留空则不做 AI 分类 |
| `CATEGORIES` / `UNCATEGORIZED_NAME` | 分类列表与未分类目录名（默认「未分类」） |
| `PROGRESS_INTERVAL` | 进度消息刷新间隔秒数，默认 `5.0` |
| `PROXY_TYPE` / `PROXY_HOST` / `PROXY_PORT` / `PROXY_USER` / `PROXY_PASS` / `PROXY_SECRET` | 代理配置（`socks5` / `mtproxy`），留空表示直连 |
| `LIBRARY_MODE` / `NAME_TEMPLATE` / `SIDECAR_TEXT` | 媒体库模式、文件名模板与 `.txt` 原文留存 |
