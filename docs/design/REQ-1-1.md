# REQ-1-1 缓存执行核心重造 方案设计

## 1. 所属需求

- 需求编号：REQ-1（缓存功能执行核心重构）
- 需求文档：docs/requirements/REQ-1.md

## 2. 设计目标

一句话：**结构上不允许无声冻结**。四个不变量，全部由构造保证而非防御补丁：

1. running 的条目要么心跳在走，要么在有界时间内被显式判死并放行队列；
2. 磁盘日志是唯一真相：阶段迁移即刻落盘，崩溃后从真实阶段恢复，不重扫不重下；
3. 全部下载路径一条标准：存在即跳过 → .part → 体量上限 → idle 看门狗 → 校验 → 原子转正；
4. HTTP 契约逐字节兼容，client.js 零改动。

## 3. 技术方案

### 3.1 技术选型

- **零新依赖**：threading.Timer + asyncio.run_coroutine_threadsafe + JSON 原子写，全部现有基建
- 新模块 `tgview_api/executor.py` 承载执行核心；server.py 保留 HTTP 壳，只换挂接点
- queue.json schema v1 → v2：**只增不删**，v1 文件直接可读

### 3.2 架构设计（四层）

```
server.py (HTTP 壳, 不动)  ──/queue 动作──►  executor.py
                                              ├─ L1 Journal   状态日志（唯一真相）
                                              ├─ L2 Supervisor 监督层（调度+死表+收尸）
                                              ├─ L3 Executor  统一下载执行器
                                              └─ (复用) _download_parallel / _verify_media
                                                                 / bulk 工具族 / 镜像
```

#### L1 状态日志层（Journal）

条目状态机，`phase` 表数据阶段、`status` 表执行位置：

| phase | 含义 | 迁移时机（全部即刻原子落盘） |
|---|---|---|
| scan | 翻页扫描中 | 游标逐页推进落盘（沿用 v1 语义） |
| scan_done | **全量/续扫翻完** | **扫描完成瞬间**：head=page_max 落盘、cursor 清空（修状态空洞的核心） |
| drain | 排水：lane 啃下载积压 | 进入即记 drain_pending；减到 0 → 下阶段 |
| topics | 子分组逐个（每 topic 内部重复 scan→scan_done→drain） | topics_done_ids 逐个追加落盘 |
| done | 完成 | finished_at 落盘 |

- **排水积压是可推导状态**：镜像已扫消息 − 盘上已有文件 = 待排水清单。崩溃后由 Journal+镜像+磁盘重建，不重扫（v1 缺口：此状态在盘上无表示）
- **计数分家（v2 关键）**：本轮页/图/视频/跳过/错误计数进 `progress.run` 子树，每轮重置，不跨轮存活；持久水位（heads/cursors/scan_at/topics_done_ids）保持 v1 语义——数字不再说谎
- 心跳 hb 写在 run 子树：扫描每页 + 每个媒体完成时更新

#### L2 监督层（Supervisor）

- **调度器不再阻塞在执行上**：循环只做「无活跃条目且 state=running → 取下一个 pending → 派 ItemSupervisor 线程」+「检查活跃监督者活性」
- **ItemSupervisor（每条目一个，独立线程）**：
  - 持有 run_coroutine_threadsafe 的 Future 与期限登记；
  - **线程级死表**：threading.Timer 周期读 Journal 的 hb（经锁快照，**不经 asyncio loop**）——loop 被压死不会瘫痪死表，这正是 v1「超时集体失效」死法的构造性解
  - 心跳停滞超限（默认 300s，settings 可配）→ **收尸三段式**：cancel → 有界等回收（60s）→ 未收尸承认悬空（日志记名，条目判 failed「心跳停滞」并附最后 hb，释放队列位）
  - 停止/取消同路径：置停 + cancel + 有界回收——运行中条目取消不再冻死队列
- **双层互守**：Supervisor 监督执行协程；调度器监督 Supervisor 自身活性（监督者心跳也进 Journal）——监督线程崩了同样有界判死

#### L3 统一执行器（download_media_unified）

单一入口，三个调用方（队列排水 / 预抓 pfimg·pfvid / 用户下载任务）全走它：

```
1 存在即跳过（_bulk_existing 幂等，候选扩展名族）
2 目标写 {final}.part
3 体量上限 = min(2400, max(600, size/300000)) 秒   ← 预抓路径已验证公式，替代一刀切 90s
4 字节级 idle 看门狗：候选路径族 120s 无增量 → kill
5 完成校验：视频 _verify_media（ffprobe）；图片新增非空+可解码校验
6 原子转正：校验通过才 os.replace(part, final)
7 失败/中断：删 .part 候选族，不留残件（坏文件不转正为"已缓存"）
```

- worker 池保留 5 路独立连接，认领逻辑不变，执行体换统一执行器
- 流填充沿用 `_download_parallel` 内核（已是正确范本），补 .part+校验对齐

#### L4 接口兼容层

- /queue GET/POST 动作语义不变（add/remove/cancel/retry/rescan/video_min/reorder/pause/stop/start/clear_done/scan）
- GET /queue 快照从 Journal 读——含 phase/run 计数/心跳年龄，心跳停滞判死由 UI 显示转为后台真实执行

### 3.3 数据模型（queue.json v2）

```jsonc
{
  "version": 2,                    // v2 新增；缺省视为 v1
  "state": "running|paused|stopped",
  "settings": { "video_min": 600, "hb_timeout": 300 },   // hb_timeout 新增
  "items": [{
    "id": "{cid}_main|{cid}_{topic}",
    "cid": 0, "topic": null, "title": "",
    "status": "pending|running|failed|done|cancelled|skipped",
    "phase": "scan|scan_done|drain|topics|done",         // v2 新增
    "progress": {
      "heads": {...}, "cursors": {...},                  // v1 原样保留
      "scan_at": {...}, "topics_done_ids": [...],        // v1 原样保留
      "run": {                                            // v2 新增：本轮临时，轮始重置
        "run_id": "...", "pages": 0, "seen": 0, "imgs": 0,
        "vids": 0, "skipped": 0, "errors": 0,
        "drain_pending": 0, "hb": 0.0
      }
    }
  }]
}
```

v1 → v2 读入推导：heads 有值 → phase 推 done/drain；仅 scan_at/cursor → scan；推导结果只影响恢复起点，不改写 v1 字段。

### 3.4 接口定义（executor.py → server.py）

- `QueueExecutor`：`start()/stop()/pause()/item_action(id, action)/snapshot()`；构造时 `_load()` 兼容 v1
- `download_media_unified(client, msg, target, *, progress_cb)`：L3 全标准
- 挂接点：Handler 的 /queue 五个分支替换为 `executor.*` 调用；其余端点不动

### 3.5 关键流程（状态迁移序列）

- **启动**：state=running → 调度器派 Supervisor → scan（游标续）→ scan_done（head 落盘）→ drain（重建积压清单）→ topics → done
- **停止/取消**：置停 → cancel fut → 收尸三段式 → 条目 pending（保留水位）→ 调度器放行
- **崩溃恢复**（kill -9 任意时刻）：_load 时 running→pending + **phase 保留**——scan 相从游标续翻；scan_done/drain 相直接重建排水清单（**跳过扫描**）；topics 相从 topics_done_ids 续
- **心跳停滞**：Supervisor 死表超限 → 收尸 → 条目 failed「心跳停滞」→ 调度器取下一个
- **重试/重扫**：重试保留水位（增量/续扫）；重扫清 phase+水位从头（语义同 v1，作用于 v2 字段）

## 4. 涉及文件

- 新增：`tgview_api/executor.py`（Journal + Supervisor + 统一执行器，预估 ~800 行）；`tests/`（假客户端单测，首次引入测试目录）
- 修改：`tgview_api/server.py`（删执行核心 ~1500 行：_queue_* / _q_* / _pf* 执行部分；/queue 挂接 executor；worker 执行体换统一执行器）；`queue.json`（schema v2，v1 兼容读）
- 不动：client.js、index.js、镜像读写、bulk 工具族、_download_parallel、_fill_stream_cache、scope/banned 闸门、verify_videos.py

## 5. 风险评估

- **切换一刀切**（新旧不并存，避免双跑）：回滚 = git revert；旧 queue.json v1 兼容读，数据无损
- **telethon cancel 失效**（已观测）：Supervisor 容忍悬空协程，记名后判死；进程重启兜底（单实例互斥 + 宿主看门狗已存在）
- **人肉节奏不变**：drain 速率/翻页间隔/FloodWait 退让全部沿用，只换收尾与监督
- 未提交的 3751 行是切换基线：P0 先提交，保证可回滚

## 6. 关联任务预估

四阶段（任务拆解在确认门②通过后进行，预估 8~12 个任务）：
P0 提交+快照 → P1 executor.py + 假客户端单测（含 kill -9 中断恢复断言）→ P2 队列切换 + 真频道强杀实测 → P3 预抓/用户下载收编 + 删旧路径 + 级联同步

## 7. 状态

- 设计状态：🔄设计稿完成，待确认门②（2026-12-27）
