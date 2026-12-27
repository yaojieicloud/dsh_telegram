# 架构设计（代码逆向梳理，2026-12-27）

## 1. 架构模式

**DSH 插件三分 + 本地桥接服务**：

```
┌─ DSH 宿主 ──────────────────────────────────────────────┐
│ index.js (host 半区)          client.js (client 半区)    │
│  探测/拉起/看门狗守护           三栏 React UI             │
│  每 60s 检查端口               直连桥接 HTTP (CORS *)     │
└────────────┬──────────────────────▲─────────────────────┘
             │ spawn + 60s 看门狗    │ fetch http://127.0.0.1:35999
             ▼                      │
┌─ tgview_api/server.py（本机 127.0.0.1:35999）────────────┴──┐
│ ThreadingHTTPServer（HTTP handler 线程池）                    │
│ _loop（asyncio：主 telethon client + 队列协程）               │
│ 5×worker 线程（各自独立 loop + 独立 telethon client）         │
│ 调度线程 / 预抓线程 / bulk 索引线程 / 镜像刷新线程             │
│ 状态文件（D:\dsh-tgview-cache）为唯一持久层                   │
└──────────────────────┬─────────────────────────────────────┘
                       │ MTProto（opentele2 + socks5 代理）
                       ▼
                 Telegram 服务器
```

关键决策：
- client.js **不经 host 桥接转发**，直接 HTTP 连 127.0.0.1:35999（server 带 CORS *）
- 无数据库：全部状态是 JSON 文件 + 文件树，原子写（tmp + os.replace）
- 单实例互斥：启动先独占探测端口（HTTPServer 关 SO_REUSEADDR）——防多实例共用会话互踢 429

## 2. 核心模块（server.py 内部分层）

| 层 | 模块 | 状态 |
|---|---|---|
| HTTP 端点层 | `Handler`（do_GET/do_POST，~40 个端点） | 稳定，REQ-1 不动 |
| 读路径 | 镜像 stale-while-revalidate（/dialogs /topics /messages 秒回+后台刷新合并）、/thread /linkpost | 稳定，REQ-1 不动 |
| 媒体服务 | /stream（渐进式管道+并行取数）、/thumb /thumbimg /avatar /file（Range 支持） | 稳定，REQ-1 不动 |
| 下载引擎 | `_download_parallel`（N 路分片偏移写同一预分配文件）、`_stream_parallel_head` | 实测可用，REQ-1 收编为统一执行器内核 |
| **执行核心** | 调度线程 `_queue_scheduler_loop` → `_queue_run_item` → `_q_walk`/`_q_walk_scope`（水位/游标/增量三态）→ `_q_lane`（图片/视频 lane）；全局 `_q` 队列 + 5×`_worker_main`（服务预抓 pfimg/pfvid + 用户下载任务）；预抓 job 族（`_pf_job`/`_pfjob_videos`/VIP 链/分组驱动） | **REQ-1 重写对象** |
| 缓存层 | bulk 归档（manifest 索引 + 文件名兜底）、streams（.part→.meta 转正 + LRU 200GB）、th_ 缩略图（bulk 原片/ffmpeg 抽帧回退）、avatars | 保留；下载标准统一到执行器 |
| 闸门 | scope.json（勾选分组才落缓存）、banned.json（封禁频道全路径不碰 Telegram） | 保留 |
| 工具 | verify_media（ffprobe）、原子写、下载路径锁（_dl_lock_for）、worker 日志（2MB 截断） | 保留 |

## 3. 模块依赖

- index.js → （无依赖，仅 node 内置 + spawn server.py）
- client.js → HTTP API（契约见 §5）；localStorage（状态快照/已读水位/滚动位置）
- server.py → telethon/opentele2（client）→ session.txt + 代理；→ ffmpeg/ffprobe/VLC（可选）；→ 状态文件
- 队列执行核心 → 主 client（lane 下载用共享 `get_client()`）；worker 池 → 各自独立 client
- 预抓 → 主 client 翻页 + worker 池落盘；gentle_cache.py → 独立进程独立 client（手动触发，已停用日常路径）

## 4. 数据流向

**读**：client fetch → handler 线程 → 镜像命中即回 + 后台线程短超时刷新（8-12s）→ 镜像合并落盘。
**媒体**：/stream 三级查找（根缓存 th_/原片 → bulk 索引 → streams 缓存）命中本地直接 Range 服务；miss 才连 Telegram（seek 先 single-flight 并行填缓存再 206）。
**写（缓存队列）**：调度线程取 pending 条目 → walk 翻页（写镜像）→ 媒体消息入 asyncio 队列 → lane 人肉节奏下载 → bulk 落盘 → 每页 _queue_save。
**写（下载/预抓）**：任务入全局 `_q` → worker 认领 → 独立 client 下载 → 完验 → TASKS/状态落盘。

## 5. 接口契约

### 5.1 HTTP 端点（client.js 依赖，REQ-1 逐字节兼容）

读：`/filters` `/dialogs` `/channel` `/messages`（before_id/after_id/dir=old/quotes/topic 参数）`/topics` `/thread` `/linkpost` `/media` `/file` `/stream` `/thumb` `/thumbimg` `/avatar` `/downloads` `/cached-videos` `/cachedvids` `/cache/stats` `/cache/scope` `/banned` `/queue` `/prefetch`(+`/summary` `/videos`)

写：`/download` `/downloads/delete` `/cached/delete` `/queue`（add/remove/cancel/retry/rescan/video_min/reorder/pause/stop/start/clear_done/scan）`/cache/scope` `/cache/clean`（lru/age/streams-all）`/banned` `/bulkstats` `/cachecheck` `/prefetch`（all/chat/videos/vip/groups/stop/day-*）`/play` `/__dbg`

约定：CORS *；OPTIONS 预检 204；错误回 JSON 500；瞬时失败回哨兵对象（`{"failed": true}`）让客户端自动重试。

### 5.2 状态文件 schema

- **queue.json**：`{state, items:[{id, cid, topic, title, status, progress:{cursors, heads, scan_at, topics_done_ids, 计数…}}], settings}`。水位语义：head=已完整处理的最新消息 ID；cursor=续扫点；scan_at=全量起步时最新 ID；重叠窗口 200 条自愈"扫过未落盘"的洞
- **prefetch-state.json**：按频道记录（vid_ 前缀为视频线），同套水位语义
- **mirror/{cid}.json**：`{dialogs?, topics?, msgs:{all|topic_id:[rows]}, threads?, _pf_ts}`（0.json 存会话列表，每频道最多 3000 条 + 50 线程）
- **bulk/{频道名}/{00_主消息流|topicN}/**：`{mid}_{标题}.{ext}` 命名 + manifest.json + posts.md（文本帖，`[mid]` 头去重）
- **downloads.json**：任务记录（重启时 downloading→error"重启中断"，queued 重新入队）

## 6. 设计模式（已验证有效的范本）

- **原子写**：tmp + os.replace，镜像 tmp 名带线程标识防并发撕坏
- **stale-while-revalidate**：所有读端点镜像秒回 + 后台短超时刷新
- **single-flight**：seek 填缓存（_FILLS + Event），等待者等填充完成再 206
- **.part → 转正**：流缓存填充/播放完验尺寸才 replace（坏缓存不转正）——**这是全库唯一正确的下载落盘范本，REQ-1 统一执行器的蓝本**
- **看门狗/熔断**：预抓 worker 的 idle 120s 取消、视频连卡 3 次暂停 600s、FloodWait 退让
- **单实例互斥**：端口独占探测（SO_REUSEADDR 关）
- **回收站**：删除先移 trash/，不硬删
- **人肉节奏**：随机间隔 + 翻页停 2-5s（防风控）

## 7. 状态管理全景

盘上（唯一持久真相）：§5.2 七张 JSON + bulk/streams/avatars 文件树。
内存（易失，重启即重建）：TASKS、_QUEUE_MEM、_PREFETCH/_PFV、_LP_MEM、_STATS_MEM、镜像刷新锁。
client localStorage：会话/分组快照、已读水位（v2）、滚动位置、最近话题、下载目录。

## 8. 认证机制

无独立认证：复用 tg-download 技能的 StringSession（每次 get_client/worker/gentle_cache 各自读文件重建 client）；opentele2 以 TelegramDesktop 官方 API 参数握手；代理从注册表现探。会话过期=整个链路 401，靠人工到 tg-download 技能续期。

## 9. 已知结构性缺陷（→ REQ-1）

逆向梳理确认五条结构性根因：工作单元无主人（协程生死委托代理物，死了无人收尸）；四条下载路径四种标准；持久状态非状态机（"扫完待排水"无盘上表示，实锤于 2026-12-27）；本轮计数混入持久 dict（数字说谎）；_loop 单点（重活压住 loop 时全部超时集体失效，HTTP 线程独立存活加剧"面板活着队列死透"）。证据链、影响、重造方案见 `docs/requirements/REQ-1.md`。
