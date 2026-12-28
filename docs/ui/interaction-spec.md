# DSH Telegram 复刻插件 — UI 交互稿 v1

> 配套原型：同目录 `ui-prototype.html`（浏览器直接打开，可点）。
> 视觉基准：TG 桌面端深色截图（2026-12-19 提供）；TG Web `/a/` 的 DOM 为哈希类名，只取列划分与地标组件作结构参照（LeftMainHeader / MiddleHeader / RightHeader / messages-layout / NewChatButton）。
> 工程模板：参照 `dsh_xexplorer`（cordis.patch.yml + client.js 单文件无构建 + host 桥接 + docs/ui 原型定稿）。

## 1. 目标与分期

把 Telegram 的核心浏览体验复刻进 DSH：分组、频道列表、频道信息、消息流；媒体消息经本地桥接服务（server.py）下载，登录态复用 `tg-download` 技能的 session。

- **P1（本稿主体）**：三栏壳 + 只读浏览：分组栏、频道/会话列表、频道信息面板、消息流渲染（视频卡/图片格/文字/引用块）。数据先接真实 MTProto（host 桥接服务）。
- **P2**：下载结合：媒体卡悬浮"下载"按钮 → client.js 直连本地桥接 `POST /download` → server.py 建下载任务（`TASKS` + `downloads.json`）入全局 `_q`，由保留的 5×`_worker_main` worker（各自独立 loop + telethon client）走 `_download_parallel` 并行分片下载（统一体量上限 `min(2400, max(600, size/300000))` + `_verify_media` 完验）→ 前端轮询 `/downloads` 把进度回显到卡片与消息流（不再调 `tg-download` 脚本）。
- **P3（按需）**：播放（VLC/本地播放器跳转）、媒体查看器、搜索频道内消息、未读同步。

## 2. 入口与挂载

- DSH 左侧插件栏出现 **Telegram 入口**（图标 + 名称），点击后主面板渲染本插件视图。
- 挂载方式照 xexplorer：`cordis.patch.yml` insert 插件条目；client.js 用 `window.__ModuleLoader__.load` 注册，渲染面 `sidebar.panellist`（入口）+ `main`（视图）。
- 配色决策点①：**自绘 TG 深色 palette**（复刻优先，不跟随 DSH 主题令牌），色值见原型；如后续想跟随 DSH 明暗主题再议。

## 3. 布局（三栏 + 抽屉）

```
┌─分组栏─┬─会话列表─┬────────────会话/频道视图────────────┐(频道信息抽屉, 可开合)
│ 图标+角标 │ 搜索框    │ 头部: 名称 / 消息数 / 搜索 / 面板按钮 │
│ 所有聊天  │ 列表项:   │ 消息流:                            │
│ 影视     │ 头像+名称  │  · 视频卡(时长角标+播放键+悬浮下载)   │
│ ...     │ +预览+时间  │  · 图片九宫格                      │
│ 底部:   │ +未读角标  │  · 文字 / 引用块(左侧竖线)          │
│ 搜索 编辑│ +置顶钉    │ 底部: 群组提示条 / 输入区(P3)       │
└────────┴──────────┴─────────────────────────────────────┘
```

组件清单与状态：

| 组件 | 内容 | 状态 |
| --- | --- | --- |
| 分组栏项 | 图标/名称 + 未读角标 | 默认 / hover / 选中（左侧高亮条） |
| 会话列表项 | 头像（色块+首字母）、名称、预览、时间、未读角标、置顶钉 | 默认 / hover / 选中（整行高亮）/ 已读 |
| 频道头部 | 名称、消息数、搜索、右面板开关 | 固定 |
| 视频卡 | 缩略（P1 用色块占位，P2 接缩略图）、时长角标、播放键、悬浮下载按钮 | 未下载 / 下载中(进度) / 已下载 |
| 图片格 | 1-3 列自适应九宫格 | 点击进媒体查看器（P3） |
| 引用块 | 左竖线 + 被引消息摘要 | 固定 |
| 频道信息抽屉 | 头像、名称、成员数、简介、静音开关、"已下载"列表 | 开 / 合 |

## 4. 交互流程

1. 进入插件 → 拉分组（folders）+ 会话列表（dialogs）→ 默认选中"所有聊天"。
2. 点分组 → 列表过滤；点会话 → 选中态 + 清角标 + 拉该会话消息流。
3. 搜索框 → 过滤当前列表（P3 扩展为频道内搜索）。
4. 视频卡悬浮 → 出现下载按钮 → 点击 → client.js 直连桥接 `POST /download`（JSON body：`chat` + `id` + `out`，可选 `topic`）→ server.py 建 `TASKS` 任务入全局 `_q` 并立即回 task JSON → 卡片轮询 `/downloads` 显示进度 → 完成后经 `_verify_media` 完验显示已下载标记。
5. 频道头部右侧按钮 → 开合信息抽屉（频道信息）。
6. 列表/消息流虚拟滚动（频道数百条、消息流长），一次只渲染可视区。

## 5. 数据源（host 桥接，决策点②）

client.js 不能直接跑 MTProto，走本地桥接服务（已落地为 `tgview_api/server.py`，Python + telethon，监听 `127.0.0.1:35999`；**复用 `tg-download` 技能的 `session.txt` 与代理探测，不调用 tg-download 脚本**）。暴露 JSON：

- `GET /filters` → 分组列表（`messages.getDialogFilters`；**决策点③**：若 Telethon 不支持或分组不全，降级为本机文件夹映射表）
- `GET /dialogs?folder=` → 会话列表（`messages.getDialogs`，含未读数、置顶）
- `GET /channel?id=` → 频道信息（`channels.getFullChannel`：名称/成员数/简介）
- `GET /messages?id=&offset=` → 消息流（`messages.getHistory`，含媒体元数据）
- `POST /download`（body：`chat` + `id` + `out`，可选 `topic`）→ **server.py 直接处理并入队缓存/下载体系**：Handler 用主 client 有界取消息（`_fetch_msg`，20s 封顶；取不到直接落 `error` 任务）建 `TASKS`（`queued`）写 `downloads.json` 并放入全局 `_q`，立即返回 task JSON；由 5×`_worker_main` worker（独立 loop + 独立 client）认领执行，前端轮询 `GET /downloads` 回进度。执行内核分工（REQ-1 后现状）：
  - **用户下载（dl）**：保留 `_download_parallel` 并行分片内核（默认 16 路）保速度，统一套体量上限 `min(2400, max(600, size/300000))` 秒 + `_verify_media` 完验（失败删残件标 `error`；重启中断恢复 `TASKS` 状态机）；
  - **`download_media_unified` 统一执行器**：直接覆盖**缓存队列排水 lane**（executor.py）与**预抓 pfimg/pfvid**（server.py worker 分支），标准为「存在即跳过 → 写 `.part` → 体量上限 600~2400s → 120s 字节级 idle 看门狗 → 嗅探补真扩展名 + 完整性校验 → `os.replace` 原子转正 → 失败清 `.part`」；
  - 用户下载保留并行分片内核并统一上限与完验标准；`tg-download` 在本插件中**只剩 session 文件复用**这一关系。

## 6. 复刻 fidelity 清单

- 深色底 `#0E1621`、列表 `#17212B`、hover `#202B36`、选中 `#2B5278`、引用竖线紫、角标红 `#F05353`、头像彩色方块的色相分布照截图取。
- 列表项排版：头像 54px 圆角方块、名称单行截断、预览单行灰字、时间右上灰字、角标右下红圆。
- 视频卡：16:9、左下时长角标黑底白字、中心白色播放三角、悬浮半透明下载钮。
- 头部：名称居中偏左、副行消息数灰字、右侧两图标（搜索/面板）。

## 7. 开放问题（等阿垚拍板）

1. 分组数据：MTProto dialog filters 优先，还是直接做本机文件夹映射？
2. 视频卡 P1 是否要拉真实缩略图（带宽/速度换 fidelity），还是色块占位到 P3？
3. 播放入口：P3 用 VLC 还是系统播放器？下载目录默认值要不要插件内可配？
4. 仓库名：`dsh_tgview`？还是并入现有 xexplorer 体系？

## 8. 原型说明

`ui-prototype.html` 可点交互：分组过滤、会话切换、未读清除、搜索过滤、信息抽屉开合、视频卡下载按钮（demo toast）。数据为内置样例，字段结构与 §5 接口一一对应。