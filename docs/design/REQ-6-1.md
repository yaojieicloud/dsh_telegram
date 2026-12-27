# REQ-6-1 离线缓存 实现设计（现状）

## 1. 所属需求

- 需求编号：REQ-6（docs/requirements/REQ-6.md）
- **性质**：本文档记录**现状设计**。REQ-1（缓存执行核心重构）落地后，本文档 §3.1-3.2 须按级联同步纪律重写（已登记 REQ-1 §9）。

## 2. 设计目标（现状）

幂等批量归档（已缓存跳过）、人肉节奏防风控、水位/游标断点续扫不重头、scope/banned 双闸门控写入面。

## 3. 技术方案

### 3.1 执行链（现状，REQ-1 重写对象）

```
调度线程(2s tick) 取 pending 条目
  └─ _queue_run_item(item)        [run_coroutine_threadsafe 上 _loop]
       ├─ 基线统计(盘上已有 imgs/vids/texts)
       ├─ _q_walk_scope: 三态策略
       │    head 有 → 增量(1 RPC 查最新, ≤head 直接 done)
       │    cursor 有 → 续扫(先补 scan_at 后新增, 再从游标往旧翻)
       │    都无 → 全量(起步记 scan_at)
       ├─ _q_walk: 逐页翻(100/页, 每页落盘)
       │    ├─ 镜像写入(msg_row)
       │    ├─ 文本帖 → posts.md 追加([mid] 去重)
       │    ├─ 媒体 → asyncio.Queue → 2×_q_lane(img 0.8-2s / vid 3-8s 节奏)
       │    └─ 游标逐页推进落盘
       └─ 主消息流完成后 GetForumTopics → 逐 topic 走同流程(topics_done_ids 记录)
```

- 水位语义（与预抓共用一套）：head=已完整处理的最新消息 ID；cursor=全量中断的续扫点（ID≥cursor 已扫过）；scan_at=全量起步时最新 ID（续扫时补它之后的新增）；重叠窗口 _Q_OVERLAP=200 条自愈
- 条目动作：cancel（pending/running）、retry（保留水位续）、rescan（清水位全量）、remove；封禁频道调度器直接标 skipped
- FloodWait：≤120s 退让重试一次，太长抛给条目 failed（UI 给重试按钮）；单 RPC 90s 封顶（wait_for）

### 3.2 全局 worker 池与预抓（现状）

- 5×_worker_main（独立 loop+client）服务全局 `_q`：用户下载任务 + 预抓 pfimg/pfvid
- 预抓：打开 scope 内频道 `_maybe_prefetch`（6h 去重）→ 翻页写镜像+媒体入队；`_pfjob_videos` 整群视频（>600s）；VIP 链（10 频道硬编码顺序）/分组驱动（VIP→乱乱→大大，同时最多 2 频道 inflight）；prefetch-state.json 持久化（vid_ 前缀视频线共存一份记录），重启回读 stopped/error 态
- 看门狗：worker 下载 120s 无字节取消换下一个（3 次封顶 _SKIP）；视频熔断连卡 3 次暂停 600s；自愈重排已停用（2026-12-26）

### 3.3 缓存层与索引

- bulk：{频道名净化60字}/{00_主消息流|topicN}/{mid}_{标题80字}.{ext}；manifest.json + posts.md；后台索引线程 60s 重建 _bulk_index（manifest mid + 文件名兜底，请求路径绝不现算 walk）
- /cachecheck：单频道帖子是否已缓存（manifest mids 30s 缓存 + 文件名兜底）→ 消息流 hdd 角标
- /bulkstats：会话列表足迹徽章；/cachedvids：缓存视频搜索（_TITLE_CID_MEM 标题→cid 反查）
- scope.json：ids null=从未设置（默认标题匹配 大大/VIP/乱乱）/[]=明确清空；titles 仅展示
- banned.json：封禁频道全部路径短路（/channel /messages /topics /thread /media /stream /thumb 均有 cache-only 分支）

### 3.4 停用件（保留代码）

gentle_cache.py（独立补抓进程，人肉节奏双 lane）、定时启停（白天 9-19/夜间 23-5）、自愈重排线程——2026-12-26 决策停用，日常路径为手动浏览落盘+缓存队列。

## 4. 涉及文件

- 现状文件：server.py（执行核心 ~1500 行：_queue_* 族、_q_* 族、_pf* 族、_worker_main、scope/banned、verify）；gentle_cache.py；verify_videos.py；queue.json/prefetch-state.json/scope.json/banned.json

## 5. 风险评估（现状已知缺陷 → 全部归 REQ-1）

调度线程 fut.result() 无界（挂死=队列冻结）；walk join 无界（运行中取消会冻死）；lane 一刀切 90s 超时杀长视频；计数器挂共享 dict 跨轮混入；「扫完待排水」无盘上表示（崩溃=重扫）；下载直写无 .part 转正与图片校验。详见 REQ-1 §2 证据链。

## 6. 关联任务预估

无（已实现；结构改造全部归 REQ-1 任务树）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27；REQ-1 落地后须重写）
