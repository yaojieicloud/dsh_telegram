# REQ-6-1 离线缓存 实现设计（现状）

## 1. 所属需求

- 需求编号：REQ-6（docs/requirements/REQ-6.md）
- **性质**：本文档记录**现状设计**。已按 REQ-1 级联同步义务（REQ-1 §9 第 1 项）在 REQ-1 执行核心落地切换后重写 §3.1-3.2、§4、§5（新核心设计依据 `docs/design/REQ-1-1.md` §3.2-3.3）。

## 2. 设计目标（现状）

幂等批量归档（已缓存跳过）、人肉节奏防风控、phase 状态机 + 水位/游标断点恢复不重头、scope/banned 双闸门控写入面、监督者保证队列结构上不允许无声冻结。

## 3. 技术方案

### 3.1 执行链（现状：executor.py 四层结构）

入口：`server.py` HTTP Handler 把 `/queue` 各动作直接调 `EXECUTOR.*`（`QueueExecutor` 实例），`GET /queue` 经 `_queue_snapshot_v2()` 从 Journal 快照组装（把 `progress.run` 计数摊平进 `progress` 兼容 v1 client.js 契约）。执行核心全部在 `tgview_api/executor.py`：

```
调度线程 QueueExecutor._dispatch_loop(2s tick)
  │  只做：state=running 且无存活监督者 → 取下一个 pending → 封禁标 skipped
  │       → 启动一个 _ItemSupervisor 独立线程（不阻塞在协程执行上）
  │  双层互守：监督者线程死亡且无结论(outcome=None) → 判 failed「监督者线程死亡」放行
  └─ _ItemSupervisor（每条目一个 daemon 线程，tgv-sup-*）
       ├─ begin_run：status=running，重置本轮临时 progress.run（计数分家）
       ├─ fut = run_coroutine_threadsafe(_run_item, _loop)
       ├─ 循环 fut.result(timeout=poll_s=5s) + 线程级死表读 Journal run.hb（锁内快照，不经 loop）
       ├─ 死表 hb_timeout=300s 停滞 → cancel → 有界回收 60s(corpse_grace_s) → 判悬空 failed 放行
       └─ 停止/取消：先给 30s 宽限(stop_grace_s)让协程单元边界自收，超时强 cancel → 条目回 pending 保水位

QueueExecutor._run_item(item)（协程体，按 Journal.phase 决定恢复起点）
  ├─ 基线统计 base_imgs/vids/texts（盘上已有）
  ├─ phase=scan（或 done 重试走增量）→ _scan_scope：
  │    模式：cursor 有→续扫；head 有且无 cursor→增量(head-200+1 窗口)；都无→全量(记 scan_at)
  │    逐页(100/页)：写镜像 _mirror_merge + 纯文本帖 posts.md（[mid] 去重）+ 游标逐页原子落盘
  │    ※ 扫描只写镜像/posts.md，不下载、不入内存队列
  ├─ complete_scope(phase=scan_done)：head=max_id 落盘 + 清 cursor + phase=scan_done 同一次原子写（修状态空洞）
  ├─ phase=drain（scan_done/drain 恢复直进此步，跳过扫描）→ _drain_scope：
  │    积压 = 镜像已扫媒体 − 盘上已有文件（_missing_media 推导，drain_pending 开局落盘）
  │    批量取消息(100/批，每批刷 hb) 边取边喂 img_q/vid_q 两条 lane（图 0.8-2s / 视频 3-8s 节奏）
  │    lane 调 download_media_unified；task_done() 唯一扣点在 finally（无 v1 双扣）；finally 必 cancel 全部 lane 收尸（防僵尸 lane）
  │    主 scope 排完 → phase=topics
  └─ phase=topics：list_topics(GetForumTopics) → 跳过已在 topics_done_ids 的 tid，逐个 topic 走 _scan_scope→_drain_scope → mark_topic_done 落盘 → 全部完成 phase=done、status=done、finished_at 落盘
     （话题条目 topic!=None：单 scope 走 scan→scan_done→drain→done）
```

- **Journal 状态机（queue.json v2）**：`phase` 表数据阶段（scan/scan_done/drain/topics/done）、`status` 表执行位置（pending/running/failed/done/cancelled/skipped）；所有迁移与计数更新经 Journal 锁内 tmp+`os.replace` 原子写。加载时 `running`→`pending`（error="重启中断"）且保留 phase；v1 无 phase 条目按 status/heads/topic 推导（`_derive_phase_v1`），只增不删
- **水位语义**：head=已完整处理的最新消息 ID；cursor=全量中断的续扫点（ID≥cursor 已扫过）；scan_at=全量起步时最新 ID；重叠窗口 `OVERLAP=200` 条自愈
- **计数分家**：`progress.run` = `{run_id, pages, seen, imgs, vids, texts, skipped, errors, drain_pending, hb}`，每轮 `begin_run` 重置；`heads/cursors/scan_at/topics_done_ids` 持久水位保留 v1 语义；盘上基线另记 `base_imgs/base_vids/base_texts/base_cached`
- **条目动作**（`Journal.action` + `QueueExecutor.item_action`）：cancel（pending 直接 cancelled；running 置 cancelled 同时加入 `_item_stop` 交监督者掐）、retry（failed/cancelled/done/skipped → pending，保留水位与 phase）、rescan（清 cursors/heads/scan_at/topics_done_ids/run 与 total_posts，phase=scan、status=pending）、remove；封禁频道调度器直接标 `skipped`（error 注明解除封禁后重试可恢复）
- **FloodWait 与 RPC 有界**：`_guarded` 单 RPC `rpc_timeout=90s`（wait_for）封顶；FloodWait 短退让（≤120s）重试一次（`_guarded` 两轮尝试），太长抛给条目 failed（UI 给重试按钮）

### 3.2 统一下载执行器、全局 worker 池与预抓（现状）

**L3 统一执行器 `download_media_unified(client, msg, base, *, verify, idle_timeout=120, poll, on_progress, deadline)`**——直接调用方为缓存队列排水 lane 与预抓 worker 的 `pfimg/pfvid` 两处：

1. **存在即跳过**：`_existing_any(base)` 查候选扩展名族，已有即幂等返回；
2. **写 `.part`**：目标写 `base + ".part"`（telethon 对带扩展名路径原样保留）；
3. **体量上限**：`deadline = min(2400, max(600, size/300000))` 秒（300KB/s 假设，size 未知走 600s 地板），替代旧一刀切 90s；
4. **字节级 idle 看门狗**：候选族总字节 `idle_timeout`（120s）无增量 → `fut.cancel()` 并抛 `TimeoutError`（不无限等卡死协程）；字节增长时回调 `on_progress(sz)`（队列侧刷 `touch_hb`，压缩死表心跳断档窗口）；
5. **嗅探补名 + 完整性校验**：按文件魔数给 `.part` 补真扩展名（jpg/png/gif/mkv/mp4/mov/avi/wmv/flv，防 `.part` 后缀绕过 ffprobe、下游按扩展名看不见文件），再调注入的 `verify=_verify_media`（视频 ffprobe 流校验，图片非零字节非空校验）；
6. **原子转正**：`os.replace` 到 `base+ext`（若已有同名目标文件则保留现有、删本件）；
7. **失败/中断清残件**：异常、取消、超时或校验失败一律删 `.part` 候选族（`_remove_parts`），残件不转正为「已缓存」。

**流填充与其他下载路径边界（如实区分）**：

- **预抓与用户下载共用保留的全局 worker 池**：5×`_worker_main`（各自独立 loop + 独立 telethon client，断线自动断开重建、worker 崩 5s 重来）消费全局 `_q`：
  - `pfimg`/`pfvid`（预抓）：入队前 `_media_existing` 幂等检查、`get_messages` 90s 有界 → 调 `download_media_unified`（idle 120s）；TimeoutError 记入 `_SKIP`（同媒体 tries 3 次封顶跳过）并触发 `pfvid` 视频熔断（连卡 3 次暂停 600s）；成功更新 prefetch-state 计数；
  - `dl`（用户下载任务，`POST /download`）：Handler 用主 client `_fetch_msg`（20s 有界）取消息建 `TASKS`（取不到直接落 error 任务）并入 `_q`；worker 的 `dl` 分支用独立 client 取消息（90s 有界）→ 保留 `_download_parallel` 并行分片引擎（默认 `TGVIEW_DL_PARTS=16` 路）保速度，外层 `asyncio.wait_for` 套同公式体量上限（600~2400s）→ `_verify_media` 完验（不过删文件标 error）→ `TASKS` 状态机与 `downloads.json` 落盘（已知局限：dl 并行路径靠体量上限兜底而非 120s idle 看门狗，见 REQ-1-1-6）；
  - 流缓存填充 `_fill_stream_cache`：沿用 `_download_parallel`（16 路、900s 有界）+ `.part` + single-flight（`_FILLS` + Event）+ 尺寸校验后转正，内核本就立得住，REQ-1 未改；
  - `tg-download` 技能：仅复用其 `session.txt`（StringSession）与代理探测，桥接执行链不调用 tg-download 脚本。
- **预抓调度（保留件，逻辑不变）**：打开 scope 内频道 `_maybe_prefetch`（6h 去重）→ 翻页写镜像+媒体入队；`_pfjob_videos` 整群视频（>600s）；VIP 链（10 频道硬编码顺序）/分组驱动（VIP→乱乱→大大，同时最多 2 频道 inflight）；prefetch-state.json 持久化（vid_ 前缀视频线共存一份记录），重启回读 stopped/error 态；自愈重排已停用（2026-12-26，`server.py` 内 `_self_heal` 保留行为见源码）。

### 3.3 缓存层与索引

- bulk：{频道名净化60字}/{00_主消息流|topicN}/{mid}_{标题80字}.{ext}；manifest.json + posts.md；后台索引线程 60s 重建 _bulk_index（manifest mid + 文件名兜底，请求路径绝不现算 walk）
- /cachecheck：单频道帖子是否已缓存（manifest mids 30s 缓存 + 文件名兜底）→ 消息流 hdd 角标
- /bulkstats：会话列表足迹徽章；/cachedvids：缓存视频搜索（_TITLE_CID_MEM 标题→cid 反查）
- scope.json：ids null=从未设置（默认标题匹配 大大/VIP/乱乱）/[]=明确清空；titles 仅展示
- banned.json：封禁频道全部路径短路（/channel /messages /topics /thread /media /stream /thumb 均有 cache-only 分支）

### 3.4 停用件（保留代码）

gentle_cache.py（独立补抓进程，人肉节奏双 lane）、定时启停（白天 9-19/夜间 23-5）、自愈重排线程——2026-12-26 决策停用，日常路径为手动浏览落盘+缓存队列。

## 4. 涉及文件

- 现状文件：`tgview_api/executor.py`（新增执行核心模块：`QueueExecutor`/`Journal`/`_ItemSupervisor`/`download_media_unified`，约 1270 行）；`server.py`（HTTP Handler 壳与 `/queue` 挂接 `EXECUTOR.*`、`_queue_snapshot_v2` 兼容快照；保留全局 `_q` + 5×`_worker_main` worker 池、`_pf*` 预抓调度族、`_download_parallel`、`_fill_stream_cache`、scope/banned、`_verify_media`；旧 `_queue_scheduler_loop`/`_q_walk`/`_q_walk_scope`/`_queue_run_item` 执行核心已删除）；`tests/tgview_api/test_executor.py`（假客户端单测）；gentle_cache.py；verify_videos.py；queue.json（v2，兼容读 v1）/prefetch-state.json/scope.json/banned.json

## 5. 风险评估（历史缺陷修复情况与残余风险）

REQ-1 历史缺陷（详见 REQ-1 §2 证据链）逐条对应修复机制：

- 调度线程 `fut.result()` 无界挂死 → 调度线程只派监督者不阻塞执行；`_ItemSupervisor` 用不经 asyncio loop 的线程级死表监控 `run.hb`，300s 停滞即收尸（cancel → 60s 有界回收 → 承认悬空判 failed 放行）；监督者线程自身死亡由 `_dispatch_loop` 检查 `outcome is None` 判 failed 放行；
- walk join 无界/运行中取消冻死 → 停止/取消有 30s 自收宽限 + 强 cancel；排水 lane 在 `finally` 中统一 cancel 收尸、`task_done()` 唯一扣点；停止后条目回 pending 保留水位（真频道 pause/stop/start 控制操作实测通过）；
- lane 一刀切 90s 杀长视频 → 统一执行器体量上限 600~2400s + 120s 字节级 idle 看门狗（用户下载 dl 保留 `_download_parallel` 并行分片，靠体量上限兜底，idle 检测待回调式改造）；
- 计数器跨轮混入 → `progress.run` 轮始重置，与持久水位分家（长跑对账标准 5 随验收收尾核对）；
- 「扫完待排水」无盘上表示 → `complete_scope` 在 scan_done 一次原子写 head+清游标+phase；drain 积压由「镜像−磁盘」可推导重建（排水相真频道 kill -9 ×2 及后续两次重启实测：phase=drain 保留、head 保留、已落盘文件 mtime 零变化不重下）；
- 下载直写无转正与校验 → `.part` + 嗅探补名 + `_verify_media`（视频 ffprobe、图片非零字节非空；图片「可解码」校验未额外引入，按 `_verify_media` 现状如实记录）+ 原子转正 + 失败删 `.part`；
- **残余风险**：telethon cancel 对挂死协程可能不生效 → 承认悬空协程后靠单实例互斥 + 进程重启兜底；
- **子分组（topics）相实测进行中**：代码路径已实现，真频道全流程验收尚未收尾（曾暴露非论坛频道 topics 防护缺口等边界；排水相 kill -9、控制操作、心跳停滞 303s 真频道判死放行已有实证，详见 `docs/tasks/REQ-1-1-5.md`）。

## 6. 关联任务预估

无（离线缓存功能已实现；执行核心结构改造在 REQ-1 任务树推进，当前剩 REQ-1-1-5 真频道验收收尾，子分组相实测进行中）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27；已按 REQ-1 落地后新执行核心同步更新）
