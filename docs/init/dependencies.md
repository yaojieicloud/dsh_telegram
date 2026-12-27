# 依赖清单

## Node 侧（Host / Client）

| 依赖 | 类型 | 用途 |
|---|---|---|
| DSH 宿主插件 API | 运行时 | `window.__ModuleLoader__.load` 注册模块；`ctx.slots` 注入 `sidebar.panellist` + `main` 渲染面 |
| React | 运行时（宿主 require） | client.js UI；单文件无构建，零打包器 |
| node:child_process / node:net / node:fs / node:path | 内置 | index.js 守护：探测端口、spawn 桥接、日志落盘 |

npm 依赖：**零**（private: true，无 dependencies；通过 profile 的 `link:` 挂载为 `@local/dsh-tgview`）。

## Python 侧（tgview_api）

| 依赖 | 版本/来源 | 用途 |
|---|---|---|
| Python | 3.13.17（C:\Users\Yaojie\anaconda3\python.exe） | 运行时 |
| telethon | anaconda3 site-packages | MTProto 客户端（GetDialogs/GetHistory/GetReplies/GetForumTopics/下载） |
| opentele2 | anaconda3 site-packages | TelegramDesktop API 伪装（`OpenteleClient` + `API.TelegramDesktop`） |
| 标准库 | http.server / asyncio / threading / queue | HTTP 服务、事件循环、线程池 |

## 外部工具（按需探测，缺失则降级）

| 工具 | 探测方式 | 用途 |
|---|---|---|
| ffmpeg / ffprobe | `shutil.which` → winget Gyan 全量包路径 | bulk 视频缩略图抽帧；下载完完整性校验（moov/流索引） |
| VLC | PATH → Program Files → 注册表 | /play 外部播放；窗口顶前（AttachThreadInput + SetForegroundWindow） |

## 外部资源

| 资源 | 路径 | 说明 |
|---|---|---|
| Telegram 登录态 | `C:\Users\Yaojie\.dsh\skills\tg-download\session.txt` | StringSession 复用，不独立登录 |
| 系统代理 | 注册表 `Internet Settings`（ProxyEnable/ProxyServer） | socks5，get_client/worker/gentle_cache 三处各自探测 |
| 缓存根 | `D:\dsh-tgview-cache` | TGVIEW_CACHE 环境变量可显式覆盖，默认写死（2026-12-27 决策） |
| DSH profile | `C:\Users\Yaojie\.dsh\profiles\desktop` | `@local/dsh-tgview` link 挂载 + cordis.patch.yml 注册 |

## 已知风险

- ffmpeg/ffprobe/VLC 路径含 winget 版本号硬编码，工具升级会失效（降级行为：缩略图回退实时、校验放行、播放报错）
- opentele2/telethon 无版本锁定记录，环境重装有破坏性风险
