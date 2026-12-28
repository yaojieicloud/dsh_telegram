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
│ _loop（asyncio：主 telethon client + QueueExecutor 条目协程） │
│ 5×worker 线程（各自独立 loop + 独立 telethon client，保留）     │
│ QueueExecutor 调度线程 + 每条目 _ItemSupervisor 监督线程 /      │
│ 预抓线程 / bulk 索引线程 / 镜像刷新线程                        │
│ 状态文件（D:\dsh-tgview-cache）为唯一持久层                    │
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
| HTTP 端点层 | `Handler`（do_GET/do_POST，~40 个端点）；`/queue` 分支改挂 `EXECUTOR.*`，GET `/queue` 走 `_queue_snapshot_v2()` | 稳定，HTTP 契约逐字节兼容（REQ-1 不改契约） |
| 读路径 | 镜像 stale-while-revalidate（/dialogs /topics /messages 秒回+后台刷新合并）、/thread /linkpost | 稳定，REQ-1 不动 |
| 媒体服务 | /stream（渐进式管道+并行取数）、/thumb /thumbimg /avatar /file（Range 支持） | 稳定，REQ-1 不动 |
| 下载引擎 | `_download_parallel`（N 路分片偏移写同一预分配文件）、`_stream_parallel_head` | 实测可用；保留为用户下载 dl 与流缓存填充内核（外套统一体量上限 + 完验） |
| **执行核心** | 独立模块 `tgview_api/executor.py`（`QueueExecutor` 组装）：**L1 `Journal`**（queue.json v2 `phase` 状态机 scan/scan_done/drain/topics/done + `progress.run` 轮内计数与持久水位分家，迁移原子落盘）；**L2 `Supervisor`**（调度线程 `_dispatch_loop` 只派活不阻塞；每条目一个 `_ItemSupervisor` 独立线程，用不经 asyncio loop 的线程级死表读 `run.hb`，默认 `hb_timeout=300s` 停滞即收尸三段式 cancel → 60s 有界回收 → 承认悬空判 failed 放行；监督者线程死亡由调度器判 failed 兜底）；**L3 `download_media_unified`**（统一执行器：存在即跳过 → `.part` → 体量上限 `min(2400, max(600, size/300000))` → 120s 字节级 idle 看门狗 → 嗅探补名 + `_verify_media` → 原子转正 → 失败清 `.part`）。队列排水在 `executor.py` 内走 `_scan_scope`（只写镜像/posts.md+游标）→ `_drain_scope`（按「镜像−磁盘」推导积压，图/视频双 lane 调统一执行器）。server.py 侧旧 `_queue_scheduler_loop`/`_q_walk`/`_q_lane` 族已删除；保留全局 `_q` + 5×`_worker_main`（独立 loop/client）服务预抓 pfimg/pfvid（已改用 `download_media_unified`）与用户下载 dl（`_download_parallel`），预抓 job 族（`_pf_job`/`_pfjob_videos`/VIP 链/分组驱动）保留 | 已切换落地（REQ-1）；**子分组相真频道验收实测进行中** |
| 缓存层 | bulk 归档（manifest 索引 + 文件名兜底）、streams（.part→.meta 转正 + LRU 200GB）、th_ 缩略图（bulk 原片/ffmpeg 抽帧回退）、avatars | 保留；队列排水与预抓落盘统一到 `download_media_unified` |
| 闸门 | scope.json（勾选分组才落缓存）、banned.json（封禁频道全路径不碰 Telegram） | 保留（封禁频道入队条目由调度器标 skipped） |
| 工具 | `_verify_media`（视频 ffprobe、图片非零字节非空）、原子写、下载路径锁（_dl_lock_for）、worker 日志（2MB 截断） | 保留 |

## 3. 模块依赖

- index.js → （无依赖，仅 node 内置 + spawn server.py）
- client.js → HTTP API（契约见 §5）；localStorage（状态快照/已读水位/滚动位置）
- server.py → `executor.QueueExecutor` / `download_media_unified`（同目录 `executor.py`，零 telethon 硬依赖，loop/client/pager/list_topics/verify/banned 全由 server.py 注入）；telethon/opentele2（client）→ session.txt + 代理；ffmpeg/ffprobe/VLC（可选）；状态文件
- 队列执行核心 → `_queue_client_factory` 返回共享主 client `get_client()`（跑在共享 `_loop` 上，断线自动重建）；`_queue_pager` 用主 client `get_messages`（main）/`GetRepliesRequest`（topic{id}）翻页；lane 下载在条目协程内调 `download_media_unified`（client_factory 复用主 client）→ 执行监督在独立 `_ItemSupervisor` 线程
- 预抓与用户下载 → 预抓 job 族用主 client 翻页 + 保留的 5×`_worker_main`（各自独立 loop + 独立 telethon client，断线自重建）落盘：pfimg/pfvid 调 `download_media_unified`，dl 调 `_download_parallel`；gentle_cache.py → 独立进程独立 client（手动触发，已停用日常路径）

## 4. 数据流向

**读**：client fetch → handler 线程 → 镜像命中即回 + 后台线程短超时刷新（8-12s）→ 镜像合并落盘。
**媒体**：/stream 三级查找（根缓存 th_/原片 → bulk 索引 → streams 缓存）命中本地直接 Range 服务；miss 才连 Telegram（seek 先 single-flight 并行填缓存再 206）。
**写（缓存队列）**：`_dispatch_loop`（2s tick）取 pending 条目 → 封禁标 skipped，否则派 `_ItemSupervisor` 线程（`begin_run` 重置 `progress.run`）→ 按 `phase` 恢复或进 `_scan_scope` 逐页写镜像+posts.md、游标落盘（`touch` 刷 `run.hb`）→ `complete_scope` 一次原子写 head+清游标+`phase=scan_done` → `_drain_scope` 从「镜像已扫媒体 − 盘上已有文件」推导积压（`drain_pending` 落盘），边批量取消息（每批刷 hb）边喂图/视频双 lane 调 `download_media_unified` → `.part` → 校验 → 原子转正 bulk 落盘，逐单元更新 `run` 计数与 `task_done`（`finally` 唯一扣点）→ 主流程后 `phase=topics` 逐个话题重复 scan/drain 并记 `topics_done_ids`（子分组相**实测进行中**）→ `phase=done`。每次 Journal 变更均原子写 queue.json。
**写（下载/预抓）**：用户下载 `POST /download` 建 `TASKS` 任务落盘 `downloads.json` 并入全局 `_q`；预抓媒体任务（pfimg/pfvid dict）入同一 `_q` → 5×`_worker_main` 认领：dl 用独立 client `_download_parallel`（默认 16 路）+ 体量上限 `wait_for` + `_verify_media` 完验 → `TASKS`/`downloads.json` 落盘；pfimg/pfvid 调 `download_media_unified` → 计数更新 `prefetch-state.json` 落盘。

## 5. 接口契约

### 5.1 HTTP 端点（client.js 依赖，REQ-1 逐字节兼容）

读：`/filters` `/dialogs` `/channel` `/messages`（before_id/after_id/dir=old/quotes/topic 参数）`/topics` `/thread` `/linkpost` `/media` `/file` `/stream` `/thumb` `/thumbimg` `/avatar` `/downloads` `/cached-videos` `/cachedvids` `/cache/stats` `/cache/scope` `/banned` `/queue` `/prefetch`(+`/summary` `/videos`)

写：`/download` `/downloads/delete` `/cached/delete` `/queue`（add/remove/cancel/retry/rescan/video_min/reorder/pause/stop/start/clear_done/scan）`/cache/scope` `/cache/clean`（lru/age/streams-all）`/banned` `/bulkstats` `/cachecheck` `/prefetch`（all/chat/videos/vip/groups/stop/day-*）`/play` `/__dbg`

约定：CORS *；OPTIONS 预检 204；错误回 JSON 500；瞬时失败回哨兵对象（`{"failed": true}`）让客户端自动重试。`/queue` GET 由 `_queue_snapshot_v2()` 从 `EXECUTOR.snapshot()` 读（Journal `snapshot` 把 `progress.run` 计数摊平进 `progress` 兼容 v1 字段）并补 `cache_gb`/`last_scan` 附加字段。

### 5.2 状态文件 schema

- **queue.json（v2，v1 兼容读）**：`{version: 2, state: "running|paused|stopped", settings: {video_min}, items: [{id, cid, topic, title, status: "pending|running|failed|done|cancelled|skipped", phase: "scan|scan_done|drain|topics|done", progress: {cursors, heads, scan_at, topics_done_ids, run: {run_id, pages, seen, imgs, vids, texts, skipped, errors, drain_pending, hb}}, error, total_posts, base_imgs/base_vids/base_texts/base_cached, started_at, finished_at}]}`（磁盘 `settings` 存 `video_min`；`hb_timeout` 默认 300s 是 `QueueExecutor` 构造参数，不在 settings 内）。水位语义：head=已完整处理的最新消息 ID；cursor=续扫点；scan_at=全量起步时最新 ID；重叠窗口 200 条自愈"扫过未落盘"的洞。`progress.run` 为轮内临时计数与心跳（`begin_run` 每轮重置），与持久水位分家。读入兼容：v1 文件按 `status`/`heads`/`topic` 推导 `phase`（不改写 v1 字段），`running` 一律转 `pending`（error="重启中断"）并保留 `phase` 作恢复起点
- **prefetch-state.json**：按频道记录（vid_ 前缀为视频线），同套水位语义
- **mirror/{cid}.json**：`{dialogs?, topics?, msgs:{all|topic_id:[rows]}, threads?, _pf_ts}`（0.json 存会话列表，每频道最多 3000 条 + 50 线程；队列扫描写入上限 `MIRROR_CAP=10000`）
- **bulk/{频道名}/{00_主消息流|topicN}/**：`{mid}_{标题}.{ext}` 命名 + manifest.json + posts.md（文本帖，`[mid]` 头去重）；下载中途临时文件为 `{base}.part`（校验并嗅探补名后原子转正，失败清理）
- **downloads.json**：任务记录（重启时 downloading→error"重启中断"，queued 重新入队）

## 6. 设计模式（已验证有效的范本）

- **原子写**：tmp + os.replace，镜像 tmp 名带线程标识防并发撕坏；Journal 所有 phase/计数/水位迁移在同一锁内一次原子写
- **stale-while-revalidate**：所有读端点镜像秒回 + 后台短超时刷新
- **single-flight**：seek 填缓存（_FILLS + Event），等待者等填充完成再 206
- **.part → 校验 → 转正**：流缓存填充（.part+.meta 验尺寸）与统一执行器 `download_media_unified`（写 `.part` → 嗅探补真扩展名 → `_verify_media` → `os.replace` → 失败清 `.part`）共用这一标准——残件不转正为「已缓存」
- **状态机即真相 + 可推导积压**：`phase` 显式落盘区分扫描/扫完/排水/子分组/完成；排水积压不依赖内存队列，由「镜像已扫媒体 − 盘上文件」推导，崩溃后按 `phase` 恢复不重扫
- **监督者与双层互守**：调度线程不阻塞协程；`_ItemSupervisor` 线程级死表读 Journal `run.hb`（不经 asyncio loop），停滞默认 300s 触发收尸三段式（cancel → 60s 有界回收 → 承认悬空判 failed 放行）；调度线程监督监督者线程存活（死且无结论判 failed 放行）
- **看门狗/熔断**：统一执行器字节级 idle 120s 看门狗（队列排水 + 预抓 pfimg/pfvid）+ 体量上限 `min(2400, max(600, size/300000))`、预抓视频（pfvid）连卡 3 次暂停 600s、用户下载与流填充并行路径体量上限兜底、RPC 单发 90s（取消息 `_fetch_msg`）/ `_guarded` 90s 封顶与 FloodWait ≤120s 退让
- **单实例互斥**：端口独占探测（SO_REUSEADDR 关）；绑定成功（唯一监听者）后才 `EXECUTOR.start_dispatch()` 起调度，防双跑
- **回收站**：删除先移 trash/，不硬删
- **人肉节奏**：随机间隔（图 0.8-2s / 视频 3-8s）+ 翻页停 2-5s（防风控）

## 7. 状态管理全景

盘上（唯一持久真相）：queue.json（v2 Journal）、prefetch-state.json、scope.json、banned.json、downloads.json、verify-report.json、mirror/{cid}.json + bulk/streams/avatars 文件树（queue.json 为执行状态唯一真相，内存 Journal doc 为其锁内镜像）。
内存（易失，重启即重建或回读）：TASKS、QueueExecutor 运行态（`_supervisor`/`_item_stop`/`_logs`/`_paused` 等，队列事实以 queue.json 为准）、_PREFETCH/_PFV、_LP_MEM、_STATS_MEM、镜像刷新锁。
client localStorage：会话/分组快照、已读水位（v2）、滚动位置、最近话题、下载目录。

## 8. 认证机制

无独立认证：复用 tg-download 技能的 StringSession（`session.txt`，每次 get_client/worker/gentle_cache 各自读文件重建 client；**仅复用 session 文件，执行链不调用 tg-download 脚本**）；opentele2 以 TelegramDesktop 官方 API 参数握手；代理从注册表现探。会话过期=整个链路 401，靠人工到 tg-download 技能续期。

## 9. 已知结构性缺陷（→ REQ-1）

**状态：已由 REQ-1 重构解决（新核心已切换落地；子分组相真频道验收实测进行中，详见 `docs/tasks/REQ-1-1-5.md`）。** 原逆向梳理确认的五条结构性根因与当前机制对应如下（历史事故与证据链见 `docs/requirements/REQ-1.md`）：

1. **工作单元无主人（协程生死委托代理物，死了无人收尸）→ 已解决**：每条目由独立 `_ItemSupervisor` 线程持有 Future 并监督；`task_done` 唯一扣点在 lane `finally`；lane 在 `finally` 中统一 cancel 并 `gather` 收尸防僵尸撞车；监督者线程自身死亡由 `_dispatch_loop` 检查判 failed 放行（双层互守）。运行中取消/停止经 `_item_stop`/停止宽限交监督者处理，不再冻死队列。
2. **四条下载路径四种标准 → 已统一标准口径（分两类内核）**：队列排水 lane 与预抓 pfimg/pfvid 统一走 `download_media_unified`（存在即跳过→`.part`→体量上限→120s 字节级 idle 看门狗→嗅探补名与 `_verify_media`→原子转正→失败清残件）；用户下载 dl 与流填充保留 `_download_parallel` 并行分片内核（保速度），但已统一套同公式体量上限（600~2400s）与 `_verify_media` 完验（dl 失败删文件标 error；残留局限：dl 并行路径用体量上限而非 120s idle 看门狗，记于 REQ-1-1-6）。
3. **持久状态非状态机（"扫完待排水"无盘上表示）→ 已解决**：queue.json v2 `phase` 状态机每次迁移原子落盘；`complete_scope` 在 scan_done 把 head 落盘 + 清游标 + phase 迁移合并为一次原子写；drain 积压由「镜像−磁盘」推导，崩溃/重启按 `phase` 恢复（drain 相真频道 kill -9 ×2 与追加两次重启实测：不重扫、已落盘文件 mtime 零变化）。
4. **本轮计数混入持久 dict（数字说谎）→ 已解决**：本轮计数进 `progress.run` 每轮 `begin_run` 重置，与持久水位 `heads/cursors/scan_at/topics_done_ids` 分家（长跑 1:1 对账属验收标准 5 收尾项）。
5. **_loop 单点（重活压住 loop 时全部超时集体失效）→ 已解决**：`_ItemSupervisor` 死表用线程级计时循环读锁内快照的 `run.hb`，不经 asyncio loop；死表判死走 `fut.cancel` + 有界回收，不依赖 loop 响应超时回调。真频道实证：2026-12-28 07:38 排水期心跳停更，监督者 303s 判死、收尸后判悬空、条目显式 failed 并放行队列（标准 3 证据：单测 + 真频道实例）。

**实测边界与残余约束（如实记录，不写成全部验收完毕）**：排水相强杀恢复、停止/暂停/启动控制链、心跳停滞真频道判死已有实证；运行中条目 cancel、心跳判死与坏文件拦截另有假客户端单测覆盖；**子分组（topics）相全流程真频道实测尚未收尾（实测进行中）**，期间曾暴露非论坛频道 topics 防护缺口等边界问题；telethon 取消失效导致的悬空协程仍需靠承认悬空 + 进程重启兜底。
