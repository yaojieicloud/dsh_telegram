# REQ-6 离线缓存

## 1. 原始描述

> 逆向归档：从代码逆向梳理（缓存体系为交互稿之外逐步长出的能力，历史决策散见代码注释）。
> 相关决策记录：缓存改为手动浏览时落盘（2026-12-26）；缓存目录写死 D:\dsh-tgview-cache（2026-12-27）；自愈重排/定时启停停用（2026-12-26）。

## 2. 需求目标

用户把整个频道或话题的内容**离线**到本地（媒体归档 + 文字帖），之后断网/频道被封/限流也能看；下载过程按人肉节奏限速（防风控）、可断点续跑、增量只补新帖；配一套管理界面控制这一切。

**用户能力视角**：类比音乐 App 的「离线下载」——选内容、后台慢慢下、管理进度、离线消费。

## 3. 功能范围

### 3.1 要做（In Scope，现状基线）

- **加入缓存队列**：右键频道（主消息流+全部子分组）或右键话题（单个分组）入队；封禁频道禁止入队
- **批量归档落盘**：bulk/{频道名}/{00_主消息流|topicN}/，媒体 `{mid}_{标题}.ext` 命名 + manifest.json + 纯文本帖 posts.md（`[mid]` 头去重）；下载统一走 `download_media_unified`（.part 临时文件 → 体量上限/看门狗 → 校验 → 原子转正，残件不转正）
- **人肉节奏**：图片 0.8-2s/条、视频 3-8s/条（大文件下完加停）、翻页停 2-5s；FloodWait 按服务器给的秒数退让
- **三态水位断点续扫 + phase 状态机**：head（已完整处理的最新 ID）/ cursor（续扫点）/ scan_at（全量起步时最新 ID）+ 200 条重叠窗口自愈"扫过未落盘"的洞；`queue.json` v2 用 `phase`（scan → scan_done → drain → topics → done）显式记录阶段并每次迁移原子落盘：scan 只写镜像与 posts.md、游标逐页落盘，scan_done 瞬间 head 落盘+游标清空，drain 从「镜像已扫媒体 − 盘上已有文件」推导积压下载，topics 逐个推进并记录 `topics_done_ids`；重启/停止后按 phase 与水位恢复（scan 续游标、scan_done/drain 直接重建排水不重扫、topics 续 `topics_done_ids`），v1 文件兼容读入自动推导 phase
- **增量**：重试=保留水位与 phase 只补新消息和没走完的；「重新扫」=清 phase 相关水位与 run 计数从 scan 全量重来
- **队列管理面板**：启动/暂停（当前项下完再停）/停止（掐当前，有界宽限后强 cancel）；条目取消（含运行中取消，交监督者掐，不再冻死队列）/重试/重新扫/删除；pending 条目拖拽排序；全局视频时长门槛（默认 600s，低于跳过）；清已完成条目；存量视频完整性体检（ffprobe，坏文件删）；运行日志实时滚动 + 心跳停滞显示（client.js 对 running 且心跳 >60s 标「停滞」）；后台由每条目一个 `_ItemSupervisor` 监督者线程以线程级死表（不经 asyncio loop）监控 `progress.run.hb`，停滞超 `hb_timeout`（默认 300s）即收尸三段式（cancel → 有界等回收 60s → 承认悬空、判 failed 并放行后续条目）
- **计数可信**：本轮页/图/视频/跳过/错误计数与 `drain_pending`、心跳 `hb` 存于轮内临时子树 `progress.run`（每轮 `begin_run` 重置），与跨轮持久水位 `heads/cursors/scan_at/topics_done_ids` 分家；`/queue` 快照由 `Journal` 读取并把 run 计数摊平进 `progress` 保持 v1 HTTP 契约兼容
- **预抓**：打开 scope 内频道自动预抓文字+图片（6 小时内不重复）；手动整群视频预抓（>600s 才缓存）；VIP 链顺序预抓（10 个硬编码频道）/按分组优先级（VIP→乱乱→大大）串行推进（同时最多 2 频道 inflight）；按频道停（游标已落盘可续）；媒体落盘执行体已切换为统一执行器 `download_media_unified`（由保留的 5 路 `_worker_main` worker 池认领，pfimg/pfvid 直调统一执行器）
- **缓存范围闸门**：scope.json 勾选分组才落缓存（默认标题匹配：大大/VIP/乱乱），未勾选只读不写
- **封禁闸门**：banned.json 频道全路径只走本地缓存（列表/消息/媒体/队列跳过），不碰 Telegram；可手动加/解封
- **缓存内容消费**：缓存视频列表（按文件名/频道搜索）在下载管理面板的「缓存视频」页签（2026-12-27 BUG-1 修复：页签互斥+单一滚动区，/cachedvids 与 /cached-videos 两数据源按 chat:mid 收敛去重）、播放/VLC/定位原帖/删除（回收站）；消息流里已缓存帖子带 hdd 角标；话题列表带 ●/○ 缓存标记；会话列表带缓存足迹徽章
- **缓存清理**：流缓存 LRU 超上限清理 / 清空 / 按天数清理；缓存统计（streams/thumbs/media/avatars/mirror 分桶 + 当前缓存目录与进程 PID 身份核对）

### 3.2 不做（Out of Scope）

- 执行核心重造过程本身与新旧机制演进决策（属 REQ-1 范围；REQ-1 新核心已落地并切换，本文档只记录落地后的现状）
- 网盘转存、频道更新 watcher（P3 未立项）
- gentle_cache.py 独立补抓进程（保留代码，日常路径已停用）

## 4. 非功能约束

- **数据规模**：bulk 81+ GB / 32874 文件现状；流缓存 LRU 上限 200GB
- **防风控**：全部缓存路径走人肉节奏与 FloodWait 退让；预抓视频线熔断保留（`pfvid` 连卡 3 次暂停 600s / 10 分钟；单任务超时/失败跳过计数 `_SKIP` 3 次封顶）
- **可靠性（现状基线）**：单实例互斥、Journal（queue.json）与镜像原子写（tmp + os.replace）、已缓存文件存在即跳过（幂等）；`download_media_unified` 统一落盘标准（写 `.part` → 体量上限 `min(2400, max(600, size/300000))` 秒 → 120s 字节级 idle 看门狗 → 嗅探补真扩展名后校验（视频 `_verify_media` ffprobe、图片非零字节非空校验）→ `os.replace` 原子转正 → 失败/中断删 `.part` 候选族）；`_ItemSupervisor` 线程级死表 + 监督者线程死亡由调度线程判失败放行（双层互守）

## 5. 影响范围

- 涉及模块：client.js 缓存队列抽屉/缓存管理/右键菜单/各处缓存标记（零改动兼容）；`tgview_api/executor.py`（QueueExecutor / Journal / _ItemSupervisor / download_media_unified 执行核心）；server.py（HTTP Handler 壳与 `/queue`→`EXECUTOR.*` 挂接、保留的全局 `_q` + 5×`_worker_main` 独立 loop/client worker 池服务预抓 pfimg/pfvid 与用户下载 dl、`_download_parallel` 并行分片引擎、预抓 job 族、scope/banned 闸门、verify_media）；gentle_cache.py、verify_videos.py；queue.json（v2）/prefetch-state.json/scope.json/banned.json
- **与 REQ-1 的关系**：REQ-1 执行核心重构已落地切换，本文档与 REQ-6-1 已按级联同步纪律更新（登记于 REQ-1 §9 第 1 项）；REQ-1 验收实测（含子分组相）仍在收尾

## 6. 风险与约束

- 历史结构性缺陷（REQ-1 §2 的冻结事故、状态空洞、计数不可信、多路下载标准不一、_loop 单点）已由 REQ-1 新核心按构造修复；**残留风险**：telethon 协程取消失效（已观测）仍可能使 cancel 后留下悬空协程，靠监督者「有界回收 → 承认悬空判 failed 放行」与单实例/进程重启兜底
- 长视频超时：旧 lane 一刀切 90s 已废除，统一执行器改为体量上限 `min(2400, max(600, size/300000))` 秒（600~2400s）+ 120s 字节级 idle 看门狗；用户下载 dl 并行分片路径保留 `_download_parallel` 内核，靠同公式体量上限兜底（非 120s idle 看门狗，已知局限见 REQ-1-1-6）
- **子分组（topics）相**：新代码路径已落地，真频道全流程实测**实测进行中**、尚未收尾（期间曾暴露非论坛频道 topics 防护缺口等边界问题，最新实测证据见 `docs/tasks/REQ-1-1-5.md`）

## 7. 验收标准（现状基线，2026-12-27 实测）

1. 右键频道入队 → 启动 → 扫描分页推进、已缓存跳过、未缓存按节奏下载；停止→启动从断点续（游标推进可见）
2. 带子分组的频道：主消息流走完后逐个话题推进（topics_done_ids 记录；新核心 topics 相真频道全流程**实测进行中**）
3. 预抓：打开 scope 内频道自动起（6h 内不重复）；预抓状态重启后回读（persisted）
4. 封禁频道：列表带徽章、消息/媒体走本地、队列条目标「封禁跳过」
5. 完整性体检：扫 bulk/streams/Downloads 下 tgview 命名视频，坏文件删并出报告

## 8. 状态

- 梳理状态：✅已确认（逆向归档 2026-12-27；已随 REQ-1 落地同步执行链现状）
- 设计状态：1/1（REQ-6-1 已按 REQ-1 新核心重写同步）
- 任务状态：0/0（功能已实现；REQ-1 执行核心已切换落地，REQ-1 验收子分组相实测进行中）
