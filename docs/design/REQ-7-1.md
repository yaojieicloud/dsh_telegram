# REQ-7-1 连接层与架构治理 方案设计

## 关联链接

- 上游需求：docs/requirements/REQ-7.md
- 下游任务单：docs/tasks/REQ-7-1-{K}.md（③任务确认后列出）
- 同级（相关 BUG 单）：docs/issues/BUG-2.md（触发单）
- 相关：docs/requirements/REQ-1.md（执行核心保留，仅改 client_factory 注入）
- 验收报告：docs/acceptance/ACC-REQ-7.md

## 1. 所属需求

- 需求编号：REQ-7
- 需求标题：连接层与架构治理（BUG-2 触发）
- 需求文档：docs/requirements/REQ-7.md

## 2. 设计目标

- 设计目标：把 BUG-2 暴露的连接层/内存/速率/宿主四个面治本——3 连接硬规则 + 路级隔离自愈 + 速率有界 + 失败显式可恢复 + 看门狗杀干净再拉起 + 内存自保护 + 资源收口；服务结构上不允许无声冻结/风暴/内存棘轮。
- 范围边界：本设计只做 REQ-7 声明的事（硬切换：旧连接层 + stdlib HTTP 整体拆、FastAPI + 三路替；状态文件保全）；超出 REQ-7 的事（P3 追剧、client.js 改动、存量重复文件清理）不进本设计。

## 3. 技术方案

### 3.1 技术选型与关键决策

| 决策点 | 候选方案 | 选定 | 理由 | 代价 |
|--------|----------|------|------|------|
| HTTP 框架 | stdlib http.server 保留 / FastAPI 整体迁 | FastAPI 整体迁（本期，不分期） | 阿垚①门「要改就一次改好了」；异步契合 telethon；可维护 | ~40 端点重写 + 回归风险（契约冻结 + 逐端点以现有契约为基线缓解） |
| 连接拓扑 | 6 连接（1 主 + 5 worker）/ 2 连接 / 3 连接 | 3 连接（图片文本 / 视频 / 浏览各一） | 阿垚定案：视频卡住不拖死图片文本；浏览专用 | 3 连接共 1 session 仍有 msg_id 失序（较 6 条减半；退避+重试兜底） |
| 连接创建 | 分散创建（get_client / _worker_main / gentle_cache 各自建） | 连接工厂统一创建 + 硬计数（3 槽，第 4 个 = 报错+停） | 阿垚「绝不允许第 4 个」落成代码规则 | 工厂是建连单点（fail-fast 即需求） |
| 路线程模型 | 3 线程各带自有 loop+client（现 worker 模式）/ 3 client 共享单 loop | 3 线程各带自有 loop | 隔离（卡住的路不堵别路）；复用已验证 worker 模式；避免 _loop 单点（REQ-1 教训） | 3 个 loop 开销（可接受） |
| 浏览并发 | 在途=1 严格排队 / 小上限（如 4） | 在途=1 严格排队 + 查新 15s 超时安全阀 | 阿垚定案「免得死掉」；最简防风暴 | 打开频道时请求顺序到达（多数走本地，快） |
| 视频分片并发 | 4 / 16（旧） | 4 | 代理按请求数限流；阿垚 §6.3 定案 | 吞吐下降（C5 实测留档） |
| 插队规则 | 干净边界（收完当前步）/ 硬砍 | 硬砍 + 删在跑未完成文件（.part 清掉） | 阿垚①门「直接删掉就好了」；kill -9 实测同机制（.part 不转正、状态原子） | 浪费部分已下载字节（可接受） |
| 看门狗 | 保留现状（探端口+无限拉起）/ 降级 / 删除 | 降级：进程死→杀干净再拉起（PID 文件+验身→优雅停→10s 强杀→验死+端口放开→拉起），≤3 次/30min 停+告警 | 阿垚：治愈而非看门狗乱拉；杀干净规则 | 崩溃循环到顶需人工介入（显式告警） |
| 内存自保护 | 看门狗盯内存 / 服务自盯+干净边界自重启 / 不做 | 服务自盯 commit，>6GB → 干净边界优雅自重启（phase 恢复） | 阿垚认可 6GB；治愈内置；phase 状态机使重启安全 | 自重启打断在跑工作（干净边界限损） |
| 速率总量 | 全局请求闸门（在途上限+优先级）/ 各路串行 | 各路串行 + 浏览在途=1 + 视频分片 4 + 每路 429 退避/熔断 | 比全局闸门简（阿垚：小软件别搞复杂）；各路串行+分片 4 使总量低于代理限 | 跨路突发仍可能（3 路×小并发，有界；429 退避兜底） |
| 状态文件 | 新 schema / 保留现有 | 保留（queue.json v2 等 schema 不变；F-9 断点续跑复用 Journal） | 数据保全硬约束；REQ-1 Journal 已断点续跑 | 无 |
| gentle_cache.py | 保留停用 / 删除 / 并入图片文本路 | 删除 | 阿垚认可；潜在第 4 连接 | 其手动补抓能力丧失（由缓存路吸收） |

### 3.2 架构设计

```
index.js（宿主，降级后）
  └─ 只管进程存活：进程死 → 杀干净再拉起（≤3 次/30min → 停+告警）；不建连接、不看内存

server.py（单进程，薄入口：读配置 + 起 uvicorn）
  └─ app.py（FastAPI，HTTP 服务）
       ├─ 浏览端点（/dialogs /messages /channel /avatar /thread /topics /stream…）→ 派浏览路（带超时）
       ├─ 控制端点（/queue /download /cache…）→ 派调度/监督
       └─ 契约冻结：路径/参数/返回形状不变；仅 additive 字段（_stale、熔断态）
  └─ roads.py（连接工厂 + 路线程框架）
       ├─ 连接工厂：3 槽硬计数（图片文本/视频/浏览），第 4 个 = 报错+停
       ├─ 路线程① 图片文本：自有 loop+client+队列；缓存扫描（逐页取消息、文本落盘）+ 图片下载；
       │    队列单位=频道/子分组串行；扫描发现视频 → 登记进视频路队列
       ├─ 路线程② 视频：自有 loop+client+队列；视频缓存下载（单文件分片 4）+ 手动下载（队首插队）
       │    + 在线播放（取块走此路）；插队=硬砍（删在跑未完成文件）
       ├─ 路线程③ 浏览：自有 loop+client；在途=1 严格排队；每请求=查 TG 新（当前页，15s 超时）
       │    → 取新（更新镜像）→ 合并本地 → 返回；失败 → 本地 + _stale
       └─ 每路：干活前验连；不健康 → 退避自重连（5→10→30→60s 封顶）；队列等待=显式状态
  └─ 调度/监督线程（不握连接）
       ├─ 推任务进各路队列
       └─ 监督 3 路：路死 → 重启路（路自退避重连）；调度死 → 监督者互守
  └─ executor.py（REQ-1 保留：Journal phase 状态机 + Supervisor + 统一执行器）
       └─ client_factory 注入改按路（图片文本路 / 视频路）；phase 恢复/断点续跑不变
  └─ 内存自监控：commit >6GB → 干净边界优雅自重启（phase 恢复）
  └─ 资源收口：_FILLS/_DL_LOCKS/_SKIP 上限；_Pipe 背压；日志轮转；bulk 增量
```

依赖链：app.py → 路线程（派发带超时）；路线程 → 连接工厂（建连）+ Journal（状态）+ TG（经代理）；监督线程 → 路线程（重启）；index.js → 进程（杀干净再拉起）。

### 3.3 数据模型

- 数据量与增长预估：与现状同（bulk 106.8 GB / streams 2.5 GB / mirror 0.03 GB；queue.json v2 条目级）；本设计不改变增长模型。
- 状态文件 schema 不变：queue.json v2 / prefetch-state.json / downloads.json / mirror/{cid}.json / bulk / streams。
- 新增文件：server.pid（PID 文件，缓存目录，看门狗杀干净用）；路队列为内存队列（状态经 queue.json + downloads.json 落盘，F-9）。

#### 3.3.1 数据迁移方案（schema 变更时必填）

- 无 schema 变更。切换步骤：快照全部状态文件 → 干净边界停（优雅）→ 杀干净验死+端口放开 → 起新服务（读状态文件、phase 恢复）→ 验证（浏览/缓存/下载各走一遍）。
- 回滚方案：git revert + 快照恢复（schema 不变，旧代码可读新状态文件）。
- 验证方式：切换后 kill -9 断点续跑回归（不重扫不重下）+ 状态文件快照 diff 无破坏性变更。
- 兼容窗口：无新旧并存期（硬切换，阿垚定案）。

### 3.4 接口定义（含错误码/异常语义）

- HTTP 端点契约冻结：~40 端点路径/参数/返回形状不变（client.js 零改动）。
- additive 字段（仅增不破坏）：浏览响应查新失败时加 `"_stale": true`（client.js 可忽略，后续可选展示）；/queue snapshot 加路状态/熔断态字段。
- 错误语义沿用：瞬时失败回哨兵 `{"failed": true}`（client.js 自动重试）；500 回 JSON 错误。

### 3.5 关键流程（数据流/状态机）

- 浏览请求：UI → app.py 浏览端点 → 浏览路队列（在途=1）→ 查 TG 新（当前页，15s 超时）→ [有新 → 取回+更新镜像；无 → 跳过] → 合并本地 → 返回（失败 → 本地 + _stale）。
- 缓存：队列条目（频道）→ 图片文本路扫描（逐页、文本落盘、Journal phase scan→scan_done→drain→topics→done）→ 图片下载（图片文本路）→ 发现视频登记视频路 → 视频路下载（分片 4、.part→校验→原子转正）→ 断点续跑经 phase。
- 插队：手动下载/播放 → 视频路队首 → 硬砍（删在跑未完成文件 .part）→ 插队任务先下。
- 自愈：路干活前验连 → 不健康 → 退避重连（5→10→30→60 封顶）→ 恢复 → 续跑；期间队列等待（显式）。
- 看门狗：index.js 60s 探 → 进程死 → 杀干净序列 → 拉起（≤3/30min）。
- 内存自保护：服务盯 commit → >6GB → 干净边界（当前单元完）→ 优雅自重启（phase 恢复）。

### 3.6 交互与页面设计（前端改动时必填）

- 页面结构与入口：client.js 零改动（契约冻结）；无新页面。
- 交互流程：不变（UI 动作 → 端点 → 路）。
- 出错与边界态提示：_stale / 熔断态经 additive 字段暴露；client.js 展示可选（后续需求）；面板 /queue 已有展示位承接路状态。

### 3.7 横切关注点清单（逐条回答，或不涉及）

- 缓存策略（缓存什么/失效策略）：mirror（浏览读）+ bulk/streams（媒体缓存）不变；bulk 索引改增量（mtime/变更目录检查，替代 60s 全量 walk）。
- 事务边界（什么算一个事务/部分失败怎么办）：Journal phase 迁移原子写（tmp+replace）不变；mirror 原子写不变；插队硬砍 = 删未完成文件 + 状态文件原子（无半写状态）。
- 配置管理（常量与限额放哪）：新增 config 模块集中常量（分片 4、在途 1、查新超时 15s、退避曲线、6GB 阈值、看门狗 3/30min、日志上限）；项目专属红线记 project-policy。
- API 版本化与兼容策略：契约冻结 v1；仅 additive 字段；无破坏性变更。
- 重试与超时预算（能否重试/幂等保证）：每路退避重连（5→10→30→60 封顶）；RPC 90s 封顶不变；查新 15s 超时；429 → 退避+熔断（路暂停+显式态）；drain 续跑幂等（镜像−磁盘推导，不重下）。
- 批处理与异步（批量/长任务怎么处理）：缓存队列各路串行（人肉节奏保留）；视频单文件分片 4；浏览在途=1；流播放经视频路（分片灌 pipe）。
- 文件与对象存储：bulk/streams/mirror 不变；.part 临时文件失败清理；E2E 用临时缓存目录（不污染真实缓存）。
- 国际化、时区与编码：不涉及变更（UTF-8、中文注释保留）。

## 4. 不变量与失败用例（先于实现）

- 正常路径：启动建 3 连接；浏览镜像优先服务；缓存按 phase 扫描/排水/下载；断点续跑。
- 边界/异常/幂等/并发/超时：
  1. 第 4 次建连 → 报错+停（工厂计数）。
  2. 路连接死 → 退避重连；队列等待（显式态）；浏览镜像服务 + miss 时 _stale。
  3. 查新超时（15s）→ 本地 + _stale；队列继续（下一请求）。
  4. 429 风暴 → 每路退避+熔断（暂停+显式态）；记忆不棘轮（有界队列+上限）。
  5. _Pipe 客户端暂停 → 背压（取数让位写数）；内存有界。
  6. 路线程崩 → 监督重启 + 路自退避重连；队列续跑。
  7. 进程死 → 看门狗杀干净再拉起（≤3/30min → 停+告警）。
  8. commit >6GB → 干净边界自重启；phase 恢复不重扫不重下。
  9. 插队（硬砍）→ 在跑未完成文件删；状态一致；插队任务先下。
  10. kill -9 任意时刻 → phase 恢复（不重扫不重下，REQ-1 机制保留）。
  11. 幂等：drain 续跑从镜像−磁盘推导（不重下）；scan 续跑从 cursor。
- 向后兼容约束：queue.json v1 可读（Journal 保留）；v2 schema 不变；client.js 零改动；HTTP 契约仅 additive。

### 4.1 测试覆盖映射

> 验收用例（用例会话写，tests/）+ 开发单元/Mock/E2E（任务单 §4）两层都覆盖每条不变量；测试会话验收按本节查覆盖。
> 2026-12-28 用例会话填入：11 条不变量与 REQ-7 §7 的 10 条验收标准均已映射。验收用例为文档承诺的验收契约测试，共 38 条；
> 当前 config.py/roads.py/app.py 尚未实现，其中 7 个验收文件收集期预期报 ModuleNotFoundError（config/roads/app），
> 其余 4 个验收文件（12 条用例）收集为绿；开发实现后由测试会话执行。「是否覆盖」列指两层用例是否已映射，非已执行通过。
> 开发测试文件名取各任务单 §4 预留名（归开发会话）；E2E 均标 `@pytest.mark.e2e` 且使用临时缓存目录（不碰 D:\dsh-tgview-cache），
> e2e marker 注册归 REQ-7-1-11（未注册前仅产生 PytestUnknownMarkWarning 警告）。

| 不变量/失败用例 | 验收用例（文件::函数） | 开发测试（任务单 §4 命令） | 所属任务单 | 是否覆盖 |
|------------------|------------------------|----------------------------|------------|----------|
| 1 第 4 次建连报错+停 | `tests/tgview_api/test_acceptance_config_and_factory.py::test_fourth_connection_errors_and_stops_factory`<br>`tests/tgview_api/test_acceptance_config_and_factory.py::test_factory_creates_three_slots_and_reuses_singletons`<br>`tests/e2e/test_acceptance_user_journey.py::test_e2e_mixed_ui_and_download_load_never_creates_fourth_connection`<br>`tests/tgview_api/test_acceptance_static_guards.py::test_no_gentle_cache_references_in_source` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2）<br>`pytest tests/tgview_api/test_config.py`（K1） | REQ-7-1-K1/K2（端点接线 K7） | ✅已映射（待实现后执行） |
| 2 路连接死退避重连+队列显式等待 | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_reconnect_backoff_curve_5_10_30_60_capped`<br>`tests/tgview_api/test_acceptance_roads_heal_contract.py::test_disconnected_road_queue_waits_visible_and_auto_resumes`<br>`tests/tgview_api/test_acceptance_browse_contract.py::test_browse_road_disconnected_serves_local_and_no_fourth_conn` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2） | REQ-7-1-K2 | ✅已映射（待实现后执行） |
| 3 查新超时→本地+_stale | `tests/tgview_api/test_acceptance_browse_contract.py::test_browse_check_new_timeout_15s_local_stale_and_queue_continues`<br>`tests/tgview_api/test_acceptance_browse_contract.py::test_browse_concurrent_ui_requests_in_flight_one_fifo` | `pytest tests/tgview_api/test_browse_road.py`（K3）<br>`pytest tests/tgview_api/test_endpoint_contract.py`（K7，additive 契约） | REQ-7-1-K3/K7 | ✅已映射（待实现后执行） |
| 4 429 风暴退避+熔断+不棘轮 | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_429_storm_backoff_and_circuit_breaker_pauses_isolated`<br>`tests/e2e/test_acceptance_soak_and_perf.py::test_e2e_soak_two_channels_drain_commit_flat_no_429_storm`<br>`tests/tgview_api/test_acceptance_resource_caps.py::test_dl_locks_container_bounded` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2）<br>`pytest tests/tgview_api/test_resource_caps.py`（K9）<br>`pytest -m e2e` + soak harness ≥24h（K11） | REQ-7-1-K2/K9 + soak（K11） | ✅已映射（待实现后执行；soak 真机长跑由测试会话执行） |
| 5 _Pipe 背压内存有界 | `tests/tgview_api/test_acceptance_resource_caps.py::test_pipe_backpressure_blocks_writer_when_client_paused` | `pytest tests/tgview_api/test_resource_caps.py`（K9） | REQ-7-1-K9 | ✅已映射（待实现后执行） |
| 6 路崩监督重启+续跑 | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_road_crash_supervisor_restarts_and_queue_continues` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2） | REQ-7-1-K2 | ✅已映射（待实现后执行） |
| 7 看门狗杀干净再拉起+封顶 | `tests/e2e/test_acceptance_watchdog.py::test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts`<br>`tests/e2e/test_acceptance_watchdog.py::test_e2e_watchdog_pid_reuse_no_wrong_kill_and_healthy_no_action` | `pytest -m e2e tests/e2e/test_watchdog.py`（K8）<br>`pytest -m e2e`（K11） | REQ-7-1-K8 | ✅已映射（待实现后执行） |
| 8 内存自保护自重启+phase 恢复 | `tests/tgview_api/test_acceptance_mem_guard.py::test_mem_guard_above_threshold_triggers_restart_and_phase_resume`<br>`tests/tgview_api/test_acceptance_mem_guard.py::test_mem_guard_below_6gb_threshold_no_restart` | `pytest tests/tgview_api/test_mem_guard.py`（K10） | REQ-7-1-K10 | ✅已映射（待实现后执行） |
| 9 插队硬砍+状态一致 | `tests/tgview_api/test_acceptance_video_imgtxt_routing.py::test_manual_download_preempts_hard_cut_deletes_part_and_state_valid`<br>`tests/tgview_api/test_acceptance_video_imgtxt_routing.py::test_online_stream_uses_video_road_connection_not_browse`<br>`tests/e2e/test_acceptance_user_journey.py::test_e2e_user_journey_browse_cache_download_play_state_and_restart` | `pytest tests/tgview_api/test_video_road.py`（K5）<br>`pytest -m e2e tests/e2e/test_video_preempt.py`（K5） | REQ-7-1-K5 | ✅已映射（待实现后执行；按①门定案硬砍，非 REQ-7 §7 旧「收完当前步」文案） |
| 10 kill -9 phase 恢复 | `tests/tgview_api/test_acceptance_journal_recovery.py::test_hard_kill_process_mid_drain_recovers_without_redownload`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded` | `pytest tests/tgview_api/`（K6，含 test_executor.py 回归）<br>`pytest tests/tgview_api/test_imgtxt_road.py`（K4）<br>`pytest -m e2e`（K11 + soak） | REQ-7-1-K6 + soak（K11） | ✅已映射（部分用例基于现有 executor，收集已绿） |
| 11 drain/scan 幂等续跑 | `tests/tgview_api/test_acceptance_journal_recovery.py::test_scan_resume_from_cursor_and_idempotent_drain_mirror_minus_disk`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_v1_queue_json_backward_compatible_and_schema_preserved` | `pytest tests/tgview_api/`（K6）<br>`pytest tests/tgview_api/test_imgtxt_road.py`（K4） | REQ-7-1-K6 | ✅已映射（基于现有 executor 的用例收集已绿） |

#### 4.1.1 REQ-7 §7 十条验收标准 → 验收用例对照（用例会话补充）

| 验收标准（REQ-7 §7） | 验收用例（文件::函数，均在 tests/ 下） |
|----------------------|----------------------------------------|
| 1 连接数=3、第 4 次报错+停 | `tgview_api/test_acceptance_config_and_factory.py::test_factory_creates_three_slots_and_reuses_singletons`；`tgview_api/test_acceptance_config_and_factory.py::test_fourth_connection_errors_and_stops_factory`；`e2e/test_acceptance_user_journey.py::test_e2e_mixed_ui_and_download_load_never_creates_fourth_connection` |
| 2 浏览在途=1；查新 15s 超时→本地+过期标记 | `tgview_api/test_acceptance_browse_contract.py::test_browse_concurrent_ui_requests_in_flight_one_fifo`；`tgview_api/test_acceptance_browse_contract.py::test_browse_check_new_timeout_15s_local_stale_and_queue_continues`；`tgview_api/test_acceptance_browse_contract.py::test_browse_fresh_check_merge_dedup_sorted_and_updates_mirror` |
| 3 插队规则（按①门定案硬砍；见 §7 文案矛盾记录） | `tgview_api/test_acceptance_video_imgtxt_routing.py::test_manual_download_preempts_hard_cut_deletes_part_and_state_valid`；`tgview_api/test_acceptance_video_imgtxt_routing.py::test_online_stream_uses_video_road_connection_not_browse` |
| 4 看门狗杀干净再拉起、30min 内第 4 次停+告警 | `e2e/test_acceptance_watchdog.py::test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts`；`e2e/test_acceptance_watchdog.py::test_e2e_watchdog_pid_reuse_no_wrong_kill_and_healthy_no_action` |
| 5 commit>6GB→干净边界自重启→phase 恢复不重扫不重下 | `tgview_api/test_acceptance_mem_guard.py::test_mem_guard_above_threshold_triggers_restart_and_phase_resume`；`tgview_api/test_acceptance_mem_guard.py::test_mem_guard_below_6gb_threshold_no_restart`；恢复面回归 `tgview_api/test_acceptance_journal_recovery.py::test_hard_kill_process_mid_drain_recovers_without_redownload` |
| 6 路自愈：路崩→监督重启+退避自重连→队列续跑 | `tgview_api/test_acceptance_roads_heal_contract.py::test_road_crash_supervisor_restarts_and_queue_continues`；`tgview_api/test_acceptance_roads_heal_contract.py::test_reconnect_backoff_curve_5_10_30_60_capped` |
| 7 soak commit 不棘轮+错误计数有界+零 429 风暴 | `e2e/test_acceptance_soak_and_perf.py::test_e2e_soak_two_channels_drain_commit_flat_no_429_storm` |
| 8 C5 吞吐改前/改后实测留档（分片 4 vs 16） | `e2e/test_acceptance_soak_and_perf.py::test_e2e_c5_video_throughput_shard4_record_and_optional_threshold`；`tgview_api/test_acceptance_video_imgtxt_routing.py::test_video_download_part_concurrency_at_most_four` |
| 9 数据保全：状态文件快照 diff 无破坏性变更 | `e2e/test_acceptance_user_journey.py::test_e2e_user_journey_browse_cache_download_play_state_and_restart`；`tgview_api/test_acceptance_journal_recovery.py::test_v1_queue_json_backward_compatible_and_schema_preserved`；`tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded` |
| 10 容器上限/_Pipe 背压/日志轮转/bulk 增量 | `tgview_api/test_acceptance_resource_caps.py::test_dl_locks_container_bounded`；`tgview_api/test_acceptance_resource_caps.py::test_fills_entries_released_after_stream_finish`；`tgview_api/test_acceptance_resource_caps.py::test_pipe_backpressure_blocks_writer_when_client_paused`；`tgview_api/test_acceptance_resource_caps.py::test_log_rotation_50mb_and_keep_3`；`tgview_api/test_acceptance_resource_caps.py::test_bulk_index_incremental_no_full_rescan_no_missed_change` |

> 公共辅助（非测试文件，不占开发测试名）：`tests/tgview_api/_acceptance_support.py`（假 TG 客户端、临时 TGVIEW_CACHE 隔离、
> 未冻结内部符号候选适配表 CANDIDATES）。用例编写中发现的文档歧义/未冻结项已汇总回报用例会话报告，交阿垚决策。

## 5. 对现有功能的影响评估（必填）

| 受影响的现有功能/页面/接口 | 影响类型（行为变化/可能回归/无影响） | 评估依据（代码位置/调用链） | 缓解措施 |
|---|---|---|---|
| 浏览端点（/dialogs /messages /channel /avatar /thread /topics） | 行为变化（查新内联合并替代后台刷新；+_stale additive） | server.py do_GET 入口 → 浏览路 | 契约冻结 + additive 字段；逐端点以现有契约为基线；回归清单 |
| /stream 在线播放 | 行为变化（取块走视频路+插队；背压） | server.py /stream → 视频路 | 契约稳定（响应形状同）；回归播放+翻页 |
| 缓存队列/下载/预抓 | 行为变化（5 worker 解散→路队列；分片 16→4；插队硬砍） | executor client_factory + _worker_main 解散 | Journal/Supervisor/统一执行器保留；断点续跑回归（kill -9） |
| /queue 控制（pause/stop/start/cancel/retry/rescan） | 行为变化（控制操作派调度/监督；状态经路队列） | server.py /queue POST | 控制全路径有界回归（REQ-1 FR-4 模式） |
| 镜像读写 / bulk 索引 / streams | 可能回归（bulk 增量；镜像不变） | _bulk_index_build / _mirror_save | 增量正确性回归；镜像不变 |
| 看门狗（index.js） | 行为变化（探端口+无限拉起 → 杀干净再拉起+封顶） | index.js | 杀干净序列回归（kill ×4） |

- 明确不受影响的部分（防止误伤）：client.js（零改动）；Journal/Supervisor/download_media_unified（保留）；session 复用；代理探测（detect_proxy）；缓存目录；状态文件 schema。
- 回归验证重点（改完优先回归哪些现有功能）：浏览翻页/镜像命中/_stale；缓存扫描断点续跑；下载插队硬砍；播放+翻页响应；看门狗杀干净；内存自重启；soak commit 曲线。

### 5.1 性能影响（必填）

- 耗时预期变化：浏览镜像命中 P95 ≤500ms（不变）；浏览查新在线 ≤15s 封顶 / 正常 P95 ≤3s（内联查新替代后台刷新——新鲜度换延迟，阿垚选新鲜度）；缓存扫描单页 ≤10s（不变）；视频缓存单文件吞吐 ≥3 MB/s（分片 4 vs 旧 16，下降预期，C5 实测留档）。
- CPU/内存预期变化：常驻 commit 稳态 ≤2 GB（vs 旧风暴 31.5 GB——治愈）；硬顶 6 GB 自重启；CPU 常态 <10% 单核、排水峰值 ≤50%。
- 测量方式：C5 改前/改后实测（视频吞吐、browse P95）；soak ≥24h commit 曲线平稳（测试会话验收标准 7）；测不了说明原因（不许"感觉"）。

## 6. 扩展点与禁止项

- 允许扩展的位置：路内任务类型（队列任务 kind）；config 模块常量；additive 响应字段。
- 不得破坏的抽象/契约：HTTP 契约（冻结，仅 additive）；Journal phase 状态机；download_media_unified 标准；client.js 零改动；状态文件 schema。
- 禁止绕行加 flag 的位置：深层函数静默 fallback / `try/except: pass` 掩盖契约冲突（REQ-1 规则保留）；第 4 条连接路径；无界队列重新引入。

## 7. 涉及文件与环境影响

### 7.1 涉及文件

- 新增文件：`tgview_api/app.py`（FastAPI app + 端点）、`tgview_api/roads.py`（连接工厂 + 路线程框架）、`tgview_api/config.py`（常量集中）；`tests/` 对应单测/Mock/E2E。
- 修改文件：`tgview_api/server.py`（改薄入口：读配置 + 起 uvicorn）、`tgview_api/executor.py`（client_factory 注入改按路）、`index.js`（看门狗降级）、`pyproject.toml`/`pytest.ini`（e2e marker）。
- 删除文件：`tgview_api/gentle_cache.py`。
- 依赖变更：+fastapi、+uvicorn（锁版本）；pytest（已有）+ e2e marker。

### 7.2 环境与部署影响

- 影响的环境（本地开发 / ECS 生产 / 其他）：仅本地（个人工具，DSH 插件）。
- 部署方式：验收通过后启用插件（include:dsh-tgview）→ 新服务起；无灰度（硬切换，阿垚定案）。
- 是否需要灰度或特性开关：否。
- 发布步骤简述：验收通过 → 启用插件 → P0 冒烟（面板能开/浏览能翻/缓存能下）→ P1 功能（下载/播放/看门狗/自保护）→ P2 数据（状态文件/缓存完好）→ REQ-1-1-5 子分组相收尾恢复。

## 8. 风险评估与应对

### 8.1 风险点

- ~40 端点重写回归风险 → 契约冻结 + 逐端点以现有契约为基线 + 回归清单（§5）。
- 代理仍限流 → 各路串行 + 分片 4 + 在途 1 + 429 退避；soak 验证（验收 7）。
- 吞吐下降（分片 16→4）→ 阿垚原意「慢慢抓」；C5 实测留档。
- FastAPI 新依赖 → 锁版本；环境重装有破坏性风险（dependencies.md 已知风险，锁版本缓解）。
- 3 连接共 session msg_id 失序 → 较 6 条减半；telethon 重试 + 退避兜底。
- 自重启打断在跑工作 → 干净边界限损；phase 恢复。
- 看门狗封顶停需人工介入 → 显式告警（面板+日志）。

### 8.2 回滚预案（必填）

- 代码回滚：git revert（一任务一 commit，逐 commit 可回）；入口/模块边界一刀切，回滚 = 回到 b7f4be9 基线 + 新模块删除。
- 数据回滚：切换前状态文件快照恢复（schema 不变，旧代码可读新状态文件）；生产写操作前备份（快照即备份）。

### 8.3 降级策略

- 浏览降级：代理坏时查新关 → 镜像 only + _stale（浏览仍可用）。
- 缓存降级：路熔断时暂停该路（显式态），浏览不受影响。
- 服务降级：看门狗到顶停 + 告警 → 人工介入（个人工具可接受）。

### 8.4 安全落实

- session.txt 不落日志/不打印（PII/密钥）；日志不含会话内容。
- HTTP 仅绑 127.0.0.1（不对外）。
- 日志轮转上限（单文件 ≤50 MB、保留 ≤3 份）。

### 8.5 可观测性

- 关键日志点（级别/格式按 project-policy 日志规范）：路验连结果、重连事件、熔断开/关、自重启、看门狗杀干净、commit 阈值触发（INFO/WARN/ERROR）。
- 上线后怎么发现问题：面板 /queue 显式态（路状态/熔断/commit，additive 字段）+ server-auto.log（轮转后）grep + Argus 宿主内存监控；级联回归触发见 §5 回归重点。

### 8.6 技术债登记

| 欠下的债 | 为什么欠 | 偿还条件（什么时候还） |
|----------|----------|------------------------|
| _stale 标记 client.js 展示未做 | 零改动目标（本期不动 client.js） | UI 需要展示过期时（下一需求） |
| bulk 增量重建初版（mtime 检查） | 快速治愈 | 增量漏变更时（bug 单） |
| 看门狗封顶停需人工介入 | 显式告警够用（个人工具） | 需要自动恢复时 |

## 9. 关联任务预估

②设计确认后拆解（预估 10~12 个任务）：config 模块 / 连接工厂+路线程框架 / 浏览路（查新合并+在途1+_stale）/ 图片文本路（扫描+图片+视频登记）/ 视频路（分片4+插队硬砍+播放）/ executor 注入改+Journal 回归 / FastAPI 端点迁移（契约冻结）+ server.py 薄入口 / index.js 看门狗降级 / 资源收口（_Pipe 背压+容器上限+日志轮转+bulk 增量）/ 内存自保护+自重启 / gentle_cache 删除 / E2E+soak 装置。

## 10. 状态

- 设计状态：✅已确认（2026-12-28 门②通过，阿垚「确认通过」；含 5 个代拟设计点认可：模块布局 / _stale additive / bulk mtime 增量 / 降级策略 / 任务预估）
  （完成标准自检：§4 不变量与失败用例 ✓ + §4.1 覆盖映射 ✓ + §5 影响评估表 ✓ + §5.1 性能影响 ✓ + §8.2 回滚预案 ✓ + §3.7 横切关注点清单 ✓ + §3.1 决策表 ✓；§3.3.1 迁移方案=无 schema 变更已写「无」✓）

## 设计变更记录

| 日期 | 改了什么 | 基于什么（来源编号） | 关联回归 |
|------|----------|--------------|----------|
| 2026-12-28 | REQ-7-1 初稿落盘 | 阿垚①门定案 + 口述（REQ-7 §1）+ BUG-2 | — |
| 2026-12-28 | ②设计确认通过（5 个代拟设计点认可：模块布局 / _stale additive / bulk mtime 增量 / 降级策略 / 任务预估）；进任务拆解 | 阿垚②确认 2026-12-28 | — |
| 2026-12-28 | §4.1 覆盖映射填全（验收用例已写，用例会话） | 用例会话 | — |
