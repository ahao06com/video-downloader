# 视频下载工具（Windows 便携版）

在 Windows 本地运行的多平台视频 / 图集下载工具。粘贴分享链接或整段分享文案 → 解析 → 勾选要保存的内容 → 选择目录 → 下载，全程在同一个页面完成。

- **当前版本**：v1.6.6（最后一个不含音乐下载模块的完整版）
- **运行环境**：Windows 10/11 x64，便携免安装
- **技术形态**：单文件原生 HTML/CSS/JS 前端 + Python 标准库 `ThreadingHTTPServer` 后端，仅监听 `127.0.0.1`

## 功能概览

| 模块 | 说明 |
| --- | --- |
| 多平台解析 | 抖音、哔哩哔哩（含分 P）、快手、微信视频号、YouTube，界面同时声明支持小红书、微博、西瓜视频等 |
| 视频下载 | 清晰度选择、任务进度轮询、取消任务、终态（完成 / 部分完成 / 失败 / 已取消）提示 |
| 图集下载 | 识别图文作品，支持勾选指定图片下载 |
| 文案 / 封面 | 标题、文案单独保存为 TXT；封面单独保存为图片，可指定独立目录 |
| 单图配乐 | 用静止图片加背景音乐生成视频（`still_media.py`：FFprobe / FFmpeg 检测静止画面与音轨） |
| 界面 | 本地壁纸（默认 / 纯色 / 自定义上传）、B 站分 P 选择、抖音播放源切换 |
| 隐私 | 服务只绑定本机回环地址，请求需携带启动时生成的 `X-Tool-Token`；`data/` 目录为运行时数据，不随仓库分发 |

## 获取完整可运行包

仓库只保存应用源码、界面资源与启动脚本。Python 运行时、ffmpeg / ffprobe、yt-dlp、node.exe 等二进制文件不打进 Git，请到 **Releases** 下载完整便携包：

> Releases 页面附件：`VideoTool-Win64-v1.6.6.zip`（原版 `视频下载工具-Win64-v1.6.6.zip`，约 137 MB；GitHub 附件名不支持中文，故使用英文名）

### 启动方式

1. 将压缩包完整解压到可写的短路径，确认能看到 `VideoTool\双击启动.cmd`；
2. 双击 `VideoTool\双击启动.cmd`（由包内 `runtime\pythonw.exe` 启动 `launch.py`，自动拉起本地服务并打开浏览器，建议使用 Edge）；
3. 启动失败可查看 `data\launch-error.log`。

## 仓库结构

```text
VideoTool/
├─ launch.py            # 入口：检查本目录服务版本，复用或启动 server.serve
├─ server.py            # 本地 HTTP 服务：解析、任务调度、平台下载器
├─ still_media.py       # 静止画面 / 音轨检测与 PNG 导出（单图配乐）
├─ web/
│  └─ index.html        # 单文件前端（HTML + CSS + 原生 JS）
├─ assets/              # 图标与默认壁纸
├─ bin/
│  ├─ sph_sign.mjs      # 视频号签名脚本（Node）
│  ├─ sph_enc.js        # 视频号加密脚本（Node）
│  └─ LICENSE           # 第三方组件许可
├─ 使用说明.txt
└─ 双击启动.cmd
```

完整便携包在此基础上还有 `runtime/`（嵌入式 Python 3.11 与依赖）与 `bin/` 下的 ffmpeg、ffprobe、yt-dlp、node.exe 及 FFmpeg 动态库；`data/` 为运行时自动生成，含登录信息，请勿提交或转发。

## 接口约定（后端主要路由）

| 请求 | 用途 |
| --- | --- |
| `GET /api/ping`、`GET /api/status` | 服务版本确认、页面初始化 |
| `GET /api/wallpaper`、`POST /api/wallpaper` | 读取 / 上传本地壁纸 |
| `POST /api/info` | 提交 `url, cookies`，返回 `info.source, media_type, canonical_url, parts, images, still_frame, asset_id, caption, thumbnail` |
| `POST /api/save-asset` | 单独保存文案（`caption`）或封面（`cover`） |
| `POST /api/download` | 创建下载任务，返回 `task_id` |
| `GET /api/task/{id}` | 查询任务快照 `state, percent, files, error` |
| `POST /api/task/{id}/cancel` | 请求取消任务 |

任务状态：`queued → running → done / partial / error / canceled`。

## 开发与调试

在 `VideoTool` 目录下执行（需配合完整便携包中的 `runtime/`）：

```powershell
.\runtime\python.exe -I -X utf8 -c "import sys,os;sys.path.insert(0,os.getcwd());import unittest;unittest.main(module=None,argv=['unittest','discover'])"
```

后台调试可执行 `.\runtime\python.exe -I launch.py --no-browser`，实际端口见 `data/runtime.json`。

## 使用提醒

- 部分平台需要登录（在界面中选择 Cookie 来源）；
- 视频号解析会向第三方服务提交链接，请勿提交私密链接；
- 仅下载有权保存的内容，遵守各平台服务条款与版权规定。
