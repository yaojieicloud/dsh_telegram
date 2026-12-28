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
| 连接创建 | 分散创建（get_client / _worker_main / gentle_cache 各自建） | `ConnectionFactory` 3 具名单例槽（imgtxt/video/browse）启动各建一次终身持有 + **全代码库唯一造连处**；重连 = 槽内换人；第 4 保险丝 = 拒第 4 槽 + 大声告警 + 停该槽那一路（其余两路照跑） | 阿垚「绝不允许第 4 个」；第 4 个只可能来自 bug 绕过工厂，停该路即可隔离不拖死整服务 | 工厂是建连单点；需静态/评审保证无旁路 `TelegramClient` 直造 |
| 路线程模型 | 3 线程各带自有 loop+client（现 worker 模式）/ 3 client 共享单 loop | 3 线程各带自有 loop | 隔离（卡住的路不堵别路）；复用已验证 worker 模式；避免 _loop 单点（REQ-1 教训） | 3 个 loop 开销（可接受） |
| 浏览并发 | 在途=1 严格排队 / 小上限（如 4） | 在途=1 严格排队 + 查新 15s 超时安全阀 | 阿垚定案「免得死掉」；最简防风暴 | 打开频道时请求顺序到达（多数走本地，快） |
| 浏览过期标记 | body 内嵌标记 / HTTP 响应头 | HTTP 响应头 `X-Tgview-Stale: 1`（additive；返回体恒为原 JSON 数组，零缓存查新失败返 `[]` + 该头） | 阿垚缺口拍板 D1/D8(g)：不破坏数组契约、client.js 零改动；不发 failed 哨兵防无限重试 | client.js 暂忽略该头（后续要展示再另提） |
| 视频分片并发 | 4 / 16（旧） | 4 | 代理按请求数限流；阿垚 §6.3 定案 | 吞吐下降（C5 基线 b772a70 实测对比留档，≥3MB/s 仅参考线） |
| 插队规则 | 干净边界（等当前项完）/ 硬砍 | 硬砍 + 删在跑未完成文件（.part 清掉） | 阿垚①门「直接删掉就好了」；kill -9 实测同机制（.part 不转正、状态原子） | 浪费部分已下载字节（可接受） |
| /queue stop 语义 | 停止全部队列含手动/播放 / 只停后台缓存 | 暂停图片文本+视频两条缓存路的后台消费；手动下载（队首插队）与在线播放照走，浏览照走 | 阿垚缺口拍板 D2：手动发起不算后台缓存 | `cache_stopped` 布尔位显式可见，`start` 恢复 |
| 看门狗 | 保留现状（探端口+无限拉起）/ 重写为标记感知 | 重写：无标记崩溃 → 杀干净再拉起（≤3/30min）；exit 86（429）→ 等 T+余量自动拉一次（30min 内 2 次 429 停封顶）；exit 87（内存）→ 保持停+告警等人工/按钮；中文通知走 DSH logger+im | 阿垚缺口拍板 D5/D7：标记退出按标记、没标记的死按崩溃；防反复限流死循环 | 看门狗需读 halt_reason.json 并区分退出码；反复 429 到顶需人工 |
| 内存自保护 | 看门狗盯内存 / 服务自盯+阈值自动重启 / 标记停+告警+人工启动 | 服务自盯 commit，>6 GiB（6×1024³ 可降）→ DSH 弹窗告警 + 标记停（exit 87）+ 启动方式（重启用插件或通知卡「重新启动服务」按钮），不自动重启，phase 续跑 | 阿垚缺口拍板 D6：「别拿重启当内存手段」；phase 状态机保证续跑安全 | 内存异常后需人工/按钮恢复（个人工具可接受） |
| 速率总量与 429 政策 | 全局请求闸门 / 各路串行 + 单路 429 长期停路 | 各路串行 + 浏览在途=1 + 视频分片 4；任一路连续 10 次 429 → 整服务干净停（写 429 标记 exit 86 + 进度落盘） | 阿垚缺口拍板 D5：429 来自共享代理，限流时整服务干净停最稳 | 未达 10 次时单路 429 仅短暂退避（roads=circuit_open），达 10 次整服务停 |
| 状态文件 | 新 schema / 保留现有 | 保留（queue.json v2 等 schema 不变；F-9 断点续跑复用 Journal） | 数据保全硬约束；REQ-1 Journal 已断点续跑 | 无 |
| gentle_cache.py | 保留停用 / 删除 / 并入图片文本路 | 删除 | 阿垚认可；潜在第 4 连接 | 其手动补抓能力丧失（由缓存路吸收） |

### 3.2 架构设计

```
index.js（宿主看门狗，重写）
  ├─ 无标记崩溃（非 86/87 且无新鲜 halt 标记）→ 杀干净再拉起（≤3 次/30min → 第 4 次死不拉 + 告警）
  ├─ 标记退出按标记：exit 86（429）→ 等 T+余量自动拉一次（30min 内 2 次 429 停则停手+告警等人工）；
  │    exit 87（内存）→ 保持停 + 弹窗告警（含「重新启动服务」动作按钮），绝不自动拉
  ├─ 中文通知走 DSH（logger + im）；server.pid 纯整数 PID + 进程表/命令行验身
  └─ 每次拉起前检查 server-auto.log：超 50MB 则 rename → 新建；不建连接、不盯内存

server.py（单进程，薄入口：读配置 + 起 uvicorn）
  └─ app.py（FastAPI，HTTP 服务 + _Pipe 所在模块）
       ├─ 浏览端点（/dialogs /messages /channel /avatar /thread /topics…）→ 派浏览路（带超时）
       ├─ 控制端点（/queue /download /cache…）→ 派调度/监督
       ├─ /stream 在线播放（在线并发流 ≤2，_Pipe 队列 64 块背压）→ 视频路取块
       └─ 契约冻结：路径/参数/返回体形状不变（/messages 恒为 JSON 数组）；additive 仅响应头 X-Tgview-Stale: 1 与 /queue 新增字段
  └─ roads.py（连接工厂 ConnectionFactory + 路线程框架）
       ├─ 连接工厂：3 具名单例槽（imgtxt/video/browse）启动各建一次终身持有；全代码库唯一造连处；
       │    重连 = 槽内换人（标断→关旧 client、丢引用→同槽建新，一槽永不活两个）；
       │    第 4 保险丝：拒第 4 槽 + 大声告警（日志/通知）+ 停该槽那一路（其余两路照跑，不整进程停）
       ├─ 路线程① 图片文本：自有 loop+client+队列；缓存扫描（逐页取消息、文本落盘）+ 图片下载；
       │    队列单位=频道/子分组串行；扫描发现视频 → 登记进视频路队列
       ├─ 路线程② 视频：自有 loop+client+队列；视频缓存下载（单文件分片 4）+ 手动下载（队首插队）
       │    + 在线播放（取块走此路）；插队=硬砍（删在跑未完成文件）；/queue stop 只停本路与图片文本路的后台缓存消费，手动下载/播放照走
       ├─ 路线程③ 浏览：自有 loop+client；在途=1 严格排队；每请求=查 TG 新（当前页，15s 超时）
       │    → 取新（更新镜像）→ 合并本地 → 返回 JSON 数组；查新失败/超时 → 本地镜像数组（零缓存则 []）+ 内部 stale 标志（由 app.py 写响应头 X-Tgview-Stale: 1）
       └─ 每路：干活前验连；不健康 → 经工厂槽内换人退避自重连（5→10→30→60s 封顶）；队列等待=显式状态（waiting_conn）
  └─ 调度/监督线程（不握连接）
       ├─ 推任务进各路队列（受 cache_stopped 约束：只约束后台缓存任务）
       └─ 监督 3 路：路死 → 重启路（经工厂槽内换人）；调度死 → 监督者互守
  └─ executor.py（REQ-1 保留：Journal phase 状态机 + Supervisor + 统一执行器 + download_media_unified）
       └─ 只改 client_factory 注入为按路从工厂取（图片文本路 / 视频路）；phase 恢复/断点续跑不变
  └─ 429 停机触发：任一路连续 10 次 429 → 算 T（FloodWaitError.seconds 或 Retry-After 优先，否则 5→10→30→60s）→ 写 halt_reason.json → 进度落盘干净停 exit 86
  └─ 内存自监控：commit >6 GiB（6×1024³ 可降）→ DSH 弹窗告警 + 写 halt_reason.json → 进度落盘干净停 exit 87（不自动重启，phase 保留供启动后续跑）
  └─ 资源收口：_FILLS(512)/_DL_LOCKS(256)/_SKIP(1024) 上限与释放；app.py 内 _Pipe 背压（64 块）；日志轮转（Python RotatingFileHandler 50MB×3 备份 + index.js 切 server-auto.log）；bulk 增量
```

依赖链：app.py → 路线程（派发带超时）；路线程 → 连接工厂（唯一建连/槽内换人）+ Journal（状态）+ TG（经代理）；监督线程 → 路线程（重启）；index.js → 进程（按退出码与 halt_reason.json 决定杀干净拉起 / 延时拉起 / 保持停）。

#### 3.2.1 重构边界（删 / 留清单，D4）

- **删（有用留、有问题删——以下全部删除，不留并行旧路径）**：
  - 连接层杂工管道：`get_client`（断线即重建逻辑）、5 worker（`_worker_main` / `_worker` / `WORKERS = 5` 池）、`_PREFETCH` / `_PF_PENDING` 预抓管道、server 内旧的无上限 `_Pipe` 实现、60s 全量 bulk walk 定时全量重建、stdlib `ThreadingHTTPServer` + `do_GET` / `do_POST` HTTP 服务层。
  - `tgview_api/gentle_cache.py`（物理删除，代码库零引用）。
  - 旧看门狗（只探端口 + 无限拉起的逻辑，在 index.js 中整段重写）。
- **留 / 复用（保留原语义，仅按下列接入点修改）**：
  - `executor.py` 的 Journal / Supervisor / 统一执行器（phase 状态机 + kill -9 恢复）——**只改 `client_factory` 注入**（按路从连接工厂取单例），内部状态机不动。
  - 镜像读写（`mirror/{cid}.json` 读写与原子落盘）。
  - bulk 工具族（`_bulk_index_*` / manifest 工具族）——改为**增量**重建（mtime/变更目录检查，不再 60s 全量 walk）。
  - `download_media_unified` 标准（`.part` → 校验 → 原子转正）。
  - 状态文件 schema：`queue.json` v2 / `prefetch-state.json` / `downloads.json` / mirror / bulk / streams 均不变、不迁移。
  - `session.txt` 复用方式、`detect_proxy` 代理注册表探测逻辑。

### 3.3 数据模型

- 数据量与增长预估：与现状同（bulk 106.8 GB / streams 2.5 GB / mirror 0.03 GB；queue.json v2 条目级）；本设计不改变增长模型。
- 状态文件 schema 不变：queue.json v2 / prefetch-state.json / downloads.json / mirror/{cid}.json / bulk / streams。
- 新增/运行时标记文件（均在缓存目录下，均为运行时小文件，不改动既有状态 schema）：
  - `server.pid`：**纯整数 PID**（只含十进制进程号文本，无 JSON/空格杂项），供看门狗配合进程表 + 命令行验身使用。
  - `halt_reason.json`：标记停小文件，**原子写**（tmp+replace），结构冻结为 `{"reason": "rate_limit_429" | "memory_limit", "wait_seconds": <数值>, "ts": <Unix 秒时间戳>}`——`reason="rate_limit_429"` 对应 exit 86（`wait_seconds` = T，未含看门狗余量），`reason="memory_limit"` 对应 exit 87（`wait_seconds` = 0）。看门狗读取时核对新鲜性（`ts` 属本次进程退出窗口，或优先以子进程退出码 86/87 为准），消费后清理/归档，防止陈旧标记误触发下一次启动的看门狗动作。
  - 路队列为内存队列（状态经 queue.json + downloads.json 落盘，F-9）。

#### 3.3.1 数据迁移方案（schema 变更时必填）

- 无 schema 变更。切换步骤：快照全部状态文件 → 干净边界停（优雅）→ 杀干净验死+端口放开 → 起新服务（读状态文件、phase 恢复）→ 验证（浏览/缓存/下载各走一遍）。
- 回滚方案：git revert + 快照恢复（schema 不变，旧代码可读新状态文件）。
- 验证方式：切换后 kill -9 断点续跑回归（不重扫不重下）+ 状态文件快照 diff 无破坏性变更。
- 兼容窗口：无新旧并存期（硬切换，阿垚定案）。

### 3.4 接口定义（含错误码/异常语义）

- HTTP 端点契约冻结：~40 端点路径/参数/返回体形状不变（client.js 零改动；`/messages` 返回体始终为 **JSON 消息数组**，不包外层 dict、不往消息对象里加字段）。
- **浏览过期标记 `_stale` 载体 = HTTP 响应头（D1 / D8(g)）**：浏览查新失败（miss 统一指**查新失败**：查新超时 15s、查新抛异常或浏览路连接不可用导致未完成在线查新）时，附加 **HTTP 响应头 `X-Tgview-Stale: 1`**（additive）：
  - 本地有镜像：HTTP 200，body = 本地镜像消息 JSON 数组，带 `X-Tgview-Stale: 1`。
  - 本地零缓存 + 查新失败：HTTP 200，body = **空列表 `[]`** + 响应头 `X-Tgview-Stale: 1`——**不发 failed 哨兵对象**（该哨兵会让 client.js 在代理坏时无限自动重试；浏览查新路径不再使用 failed 哨兵）。浏览路内部结果可携带内部 `stale: bool` 供 app.py 映射为响应头，但线上 JSON 内不出现 stale 附加字段。
  - 查新成功：HTTP 200，body = 合并后消息 JSON 数组，不带 `X-Tgview-Stale`（或仅在异常降级时置 1）。
  - client.js 零改动、暂忽略该响应头（后续要展示再另提需求）。
- **`/queue` snapshot 冻结字段（D2 / D8(b)，additive，key 名与枚举值冻结）**：
  - `roads`：object，固定 3 个 key `imgtxt` / `video` / `browse`，各自取值仅限枚举字符串 `idle` | `working` | `waiting_conn` | `circuit_open` | `halted`：
    - `idle`：路在线且无在跑工作（或 `cache_stopped=true` 时后台缓存路暂停后台消费、无后台任务在跑）；
    - `working`：路正在执行任务；
    - `waiting_conn`：连接断开/槽内换人重连中，队列显式等待；
    - `circuit_open`：429 退避窗口态（**仅未达连续 10 次停机阈值的短暂退避期间使用**；一旦达到连续 10 次 429，整服务按 D5 干净停退出，进程退出后该路状态以落盘/重启后恢复为准，不做单路长期停断）；
    - `halted`：该路被保险丝停（如第 4 连接保险丝停该槽那一路），不再接受该路新工作。
  - `watchdog`：枚举字符串 `ok` | `halted`——`ok` = 看门狗正常值守；`halted` = 看门狗已到顶停手（无标记崩溃 30min 内第 4 次死，或 30min 内第 2 次 429 标记停后不再拉起），等待人工介入。
  - `cache_stopped`：布尔值，`true` 表示两条缓存路（图片文本 + 视频）的**后台缓存消费已暂停**；`POST /queue` `action="stop"` 置 `true`，`action="start"` 恢复为 `false` 并恢复后台消费。**`cache_stopped=true` 只停后台缓存任务派发**：手动下载（队首插队）与在线播放照常走视频路，浏览请求照常走浏览路。`roads` 描述路本身状态、`cache_stopped` 描述后台缓存开关（`cache_stopped=true` 时 `imgtxt`/`video` 在无在跑后台任务时呈 `idle`，浏览 `roads.browse` 不受其影响）。
- 其余错误语义沿用现有端点基线：非浏览查新路径的原有错误处理逐端点对齐旧契约；HTTP 500 回 JSON 错误对象（非 HTML）。

### 3.5 关键流程（数据流/状态机）

- 浏览请求：UI → app.py 浏览端点 → 浏览路队列（在途=1）→ 查 TG 新（当前页，15s 超时）→ [有新 → 取回+更新镜像；无 → 跳过] → 合并本地 → 返回 JSON 数组；查新失败/超时（miss）→ 本地镜像数组（零缓存则 `[]`）+ app.py 写响应头 `X-Tgview-Stale: 1`。
- 缓存：队列条目（频道）→ 图片文本路扫描（逐页、文本落盘、Journal phase scan→scan_done→drain→topics→done）→ 图片下载（图片文本路）→ 发现视频登记视频路 → 视频路下载（分片 4、.part→校验→原子转正）→ 断点续跑经 phase。
- 插队：手动下载/播放 → 视频路队首 → 硬砍（删在跑未完成后台文件 .part）→ 插队任务先下。
- 停止按钮：`POST /queue {action:"stop"}` → `cache_stopped=true` → 暂停图片文本与视频两条缓存路的后台消费；手动下载（队首插队）、在线播放与浏览照走；`action="start"` → `cache_stopped=false` 恢复后台缓存消费。
- 自愈（重连 = 槽内换人）：路干活前验连 → 不健康 → 该槽标断 → 关旧 client、丢引用 → 连接工厂往同一槽建新 client（一个槽永不活两个）并按 5→10→30→60s 退避 → 恢复 → 续跑；期间队列等待（`waiting_conn`）。
- 429 政策：任一路出现 429 → 该次请求退避（未达阈值时 `roads.*` 可为 `circuit_open`）并累计该路**连续** 429 计数（非 429 成功请求清零）→ 任一路**连续 10 次** 429 → 计算 T（Telegram `FloodWaitError.seconds` 或代理 `Retry-After` 给了就取该值；都没给按 5→10→30→60s 退避序列取值，封顶 60s）→ 原子写 `halt_reason.json`（reason=`rate_limit_429`、wait_seconds=T、ts=now）→ 干净停、进度落盘（Journal/queue/downloads 原子写）→ **exit 86**。任一路触发即整服务停，不是只停单路。
- 看门狗（index.js）：
  - 无标记崩溃（非 86/87 退出且无新鲜标记文件）→ 杀干净序列（`server.pid` 纯整数 PID + 进程表/命令行验身 → 优雅停 → 10s 强杀 → 验死 + 端口放开）→ 拉起（30min 内 ≤3 次拉起；30min 内第 4 次死 → 停手 + 告警，`watchdog` 报 `halted`）。
  - exit 86（429 标记停）→ 读 `halt_reason.json` 得 T → 等 **T + 余量** → 自动拉起一次；若 30 分钟内已发生 **2 次** 429 标记停（即拉起后短时间内又撞 429 停）→ 不再自动拉、停手 + 告警等人工（`watchdog` 报 `halted`）。
  - exit 87（内存标记停）→ **保持停、绝不自动拉起**，发/补发可见的内存弹窗告警（含启动方式）；启动方式 = 重新启用插件（现有）或 DSH 通知卡上的「重新启动服务」动作按钮 → 启动后 phase 恢复断点续跑。
  - 中文通知统一走 DSH（logger + im；K8 开发验证哪条通道可用，E2E 断言至少一条亮），429 通知内容形如：「TG/代理限流：连续 10 次 429，需等约 X 秒。服务已干净停（进度存盘），看门狗 X 秒后自动拉起；反复限流则停手等你。」（反复到顶停手时改为明确告知已停手等人工的版本）。
- 内存自保护：服务盯 commit → 超阈值（默认 6 GiB = 6×1024³，`MEM_COMMIT_LIMIT_GIB=6`，可降）→ 发出 **DSH 弹窗告警**（可见通知，含重新启动入口）→ 干净边界停（进度落盘）并写 `halt_reason.json`（reason=`memory_limit`、wait_seconds=0）→ **exit 87**（不自动重启；phase 保留，重新启动后从断点续跑、不重扫不重下）。

### 3.6 交互与页面设计（前端改动时必填）

- 页面结构与入口：client.js 零改动（契约冻结）；无新页面。
- 交互流程：不变（UI 动作 → 端点 → 路）。
- 出错与边界态提示：浏览过期经 HTTP 响应头 `X-Tgview-Stale: 1` 传递（client.js 暂忽略、展示留后续需求）；路状态（`roads`）、看门狗状态（`watchdog`）与后台缓存停止态（`cache_stopped`）经 `/queue` 冻结 JSON 字段暴露；429 与内存异常告警经 DSH 中文通知（logger + im / 弹窗卡）触达用户，内存通知卡带「重新启动服务」动作按钮。

### 3.7 横切关注点清单（逐条回答，或不涉及）

- 缓存策略（缓存什么/失效策略）：mirror（浏览读）+ bulk/streams（媒体缓存）不变；bulk 索引改增量（mtime/变更目录检查，替代 60s 全量 walk）。
- 事务边界（什么算一个事务/部分失败怎么办）：Journal phase 迁移原子写（tmp+replace）不变；mirror 原子写不变；插队硬砍 = 删未完成文件 + 状态文件原子（无半写状态）。
- 配置管理（常量与限额放哪）：`tgview_api/config.py` 集中常量，常量名与默认值全部按 **§3.8 符号与配置冻结表** 单源读取；项目专属红线记 project-policy。
- API 版本化与兼容策略：契约冻结 v1；返回体形状不变，additive 仅新增 HTTP 响应头 `X-Tgview-Stale: 1` 与 `/queue` 新 JSON key；无破坏性变更。
- 重试与超时预算（能否重试/幂等保证）：每路重连退避 5→10→30→60s 封顶（经工厂槽内换人）；RPC 90s 封顶不变；查新 15s 超时；429 连续 10 次触发整服务 429 标记停（见 §3.5），未达阈值时单路短暂退避（`circuit_open`）；drain 续跑幂等（镜像−磁盘推导，不重下）。
- 批处理与异步（批量/长任务怎么处理）：缓存队列各路串行（人肉节奏保留）；视频单文件分片 4；浏览在途=1；流播放经视频路（分片灌 pipe）。
- 文件与对象存储：bulk/streams/mirror 不变；.part 临时文件失败清理；E2E 用临时缓存目录（不污染真实缓存）。
- 国际化、时区与编码：不涉及变更（UTF-8、中文注释保留）。

### 3.8 符号与配置冻结表（D8(c)(d)(e)）

> 本节符号名与默认值冻结，开发与验收断言以此为准；改动需走变更流程。

**config.py 常量（模块 `tgview_api/config.py`）**：

| 常量名 | 冻结默认值 | 单位/说明 |
|--------|------------|-----------|
| `VIDEO_PARTS` | `4` | 视频单文件下载分片并发数 |
| `BROWSE_INFLIGHT` | `1` | 浏览路在途请求上限（严格排队） |
| `STALE_CHECK_TIMEOUT_S` | `15` | 浏览查新超时秒数 |
| `RECONNECT_BACKOFF` | `(5, 10, 30, 60)` | 路重连退避序列（秒，末项封顶）；429 未给等待时间时 T 的退避取值序列（秒） |
| `MEM_COMMIT_LIMIT_GIB` | `6` | 内存 commit 阈值，**单位 GiB**（1 GiB = 1024³ 字节，即默认 6×1024³ = 6 GiB 触发标记停，阈值可调低） |
| `WATCHDOG_MAX_RESTARTS` | `3` | 无标记崩溃在窗口内最多自动拉起次数（第 4 次死不拉） |
| `WATCHDOG_WINDOW_MIN` | `30` | 看门狗统计窗口（分钟；崩溃 ≤3 次与 429 标记停 2 次封顶共用窗口口径） |
| `WATCHDOG_429_MAX_CONSECUTIVE` | `10` | 单路**连续** 429 触发整服务标记停的阈值 |
| `LOG_MAX_MB` | `50` | 单日志文件大小上限（MB，按二进制 50×1024² 字节） |
| `LOG_BACKUP_COUNT` | `3` | RotatingFileHandler 备份份数（活动文件 + 3 个备份） |
| `PIPE_QUEUE_CHUNKS` | `64` | `_Pipe` 有界队列块数上限（约 16 MiB/路） |
| `FILLS_CAP` | `512` | `_FILLS` 容器条目上限 |
| `DL_LOCKS_CAP` | `256` | `_DL_LOCKS` 容器条目上限 |
| `SKIP_CAP` | `1024` | `_SKIP` 容器条目上限 |
| `STREAM_MAX_CONCURRENCY` | `2` | 在线同时播放并发流上限（每路管道约 16 MiB，合计 ≤32 MiB） |
| `WATCHDOG_429_RETRY_MARGIN_S` | `5` | 看门狗 429 标记停后自动拉起前的额外余量秒数（实际等待 = T + 此余量） |

**其余冻结项**：

| 项 | 冻结值 / 位置 | 说明 |
|----|----------------|------|
| 在线并发流上限 | `STREAM_MAX_CONCURRENCY = 2`（英文名已冻结，见上 config 表） | 在线同时播放并发流 ≤2（每路管道约 16 MiB，合计 ≤32 MiB） |
| 连接工厂类 | `ConnectionFactory`（定义于 `tgview_api/roads.py`） | 持有 3 具名单例槽：`"imgtxt"`、`"video"`、`"browse"`；启动各建一次终身持有；全代码库唯一造连接处；公开取连接方法 `get_client(road)`（`road` 取上述 3 个槽名之一，返回槽内单例 client，不新建） |
| `_Pipe` 位置 | `tgview_api/app.py` 中的 `_Pipe` 类 | 有界队列（`PIPE_QUEUE_CHUNKS=64`）+ 取数侧让位写侧背压；server.py 旧内嵌无上限 `_Pipe` 删除 |
| `server.pid` 内容 | 纯整数 PID 字符串（如 `"12345"`） | 位于缓存目录；看门狗用进程表 + 命令行验身防 PID 复用误杀 |
| 标记退出码 | `86` = 429 限流干净停；`87` = 内存异常干净停 | 非 0/非 86/87 或异常终止且无新鲜标记 = 无标记崩溃；`halt_reason.json` schema 见 §3.3 |
| 日志轮转分工 | Python 自管一个 `RotatingFileHandler` 日志文件（maxBytes=`LOG_MAX_MB`×1024²、backupCount=`LOG_BACKUP_COUNT`，即活动 + 3 备份）；index.js 在拉起时按大小切 `server-auto.log`（超过 `LOG_MAX_MB` 则 rename → 新建） | Python 业务日志走自管轮转文件；stdout/stderr 重定向的 `server-auto.log` 由 index.js 在每次拉起前检查并切分，避免单文件无限增长 |

## 4. 不变量与失败用例（先于实现）

- 正常路径：启动由 `ConnectionFactory` 建 3 个具名单例连接（imgtxt/video/browse 各一次、终身持有）并终身唯一造连；浏览镜像优先服务；缓存按 phase 扫描/排水/下载；断点续跑。
- 边界/异常/幂等/并发/超时：
  1. 唯一造连与第 4 保险丝：全代码库唯一建连接处 = `ConnectionFactory`；重连 = 槽内换人（该槽标断 → 关旧 client、丢引用 → 同一槽建新，一个槽永不活两个）。第 4 个连接只可能来自 bug 绕过工厂或同槽重复造新 → 保险丝：工厂拒绝第 4 槽 + 大声告警（日志/通知）+ 停**该槽**那一路（`roads.<该路> = halted`，其余两路照跑，不整进程停）；未知槽键一律拒绝且不新建底层连接。
  2. 路连接死 → 经工厂槽内换人退避重连（5→10→30→60s 封顶）；队列等待（`waiting_conn` 显式态）；浏览返回本地镜像 JSON 数组 + 响应头 `X-Tgview-Stale: 1`（miss 统一定义为**查新失败**：查新超时或查新异常/连接不可用未完成在线查新）。本地零缓存 + 查新失败（miss）→ 返回空列表 `[]` + `X-Tgview-Stale: 1`，不发 failed 哨兵对象。
  3. 查新超时（15s）→ 本地镜像 JSON 数组（零缓存则 `[]`）+ 响应头 `X-Tgview-Stale: 1`；`/messages` body 恒为 JSON 数组，队列继续（下一请求不被卡死）。
  4. 429 政策：任一路**连续 10 次** 429 → **整个服务干净停**（进度落盘原子写、写 `halt_reason.json` `reason="rate_limit_429"` + `wait_seconds=T`、exit 86）。T 来源：`FloodWaitError.seconds` 或代理 `Retry-After`（给了就等那个），都没给按 5→10→30→60s 退避取值。看门狗认 429 标记：等 T（加余量）自动拉起一次；**封顶**——拉起后 30 分钟内发生第 2 次 429 标记停 → 看门狗不再自动拉、停手 + 中文告警等人工。未达 10 次阈值的单路 429 仅短暂退避（可呈 `circuit_open`），不做长期单路停断；内存不棘轮（有界队列+容器上限）。中文通知走 DSH（logger + im，至少一条通道实测亮）。
  5. `_Pipe`（放 `app.py`）客户端暂停 → 背压（队列上限 `PIPE_QUEUE_CHUNKS=64` 块 ≈16 MiB/路，取数让位写数）；在线并发流上限 ≤2（≤32 MiB）；内存有界。
  6. 路线程崩 → 监督重启 + 经工厂槽内换人退避重连；队列续跑（始终不绕过工厂造第 4 个活连接）。
  7. 看门狗统一规则：**标记退出**（主动停）按标记决定——exit 86（429）按不变量 4 等 T+余量拉一次 + 30min 内停 2 回封顶；exit 87（内存）保持停 + 告警，等人工/通知按钮启动；**没标记的死（崩溃）** → 杀干净（`server.pid` 纯整数 PID + 进程表/命令行验身 → 优雅停 → 10s 强杀 → 验死+端口放开）再拉起 ≤3 次/30min，到顶停手 + 告警（`watchdog` 枚举 `ok|halted`）。
  8. 内存异常政策：commit 超阈值（默认 **6 GiB = 6×1024³**，`MEM_COMMIT_LIMIT_GIB=6`，可降）→ **弹窗告警**（DSH 通知，可见）+ **标记停**（服务干净停、进度落盘、写 `halt_reason.json` `reason="memory_limit"`、exit 87）+ **给一个启动方式**（重新启用插件，或 DSH 通知卡上的「重新启动服务」动作按钮）——**不自动重启**（阿垚：「别拿重启当内存手段」），看门狗读到 87 也保持停不拉；phase 保留，重新启动后从断点续跑、不重扫不重下。
  9. 插队（硬砍）→ 在跑未完成后台文件 `.part` 直接删、不转正；状态一致（原子写）；插队任务先下。
  10. kill -9 任意时刻 → phase 恢复（不重扫不重下，REQ-1 机制保留）。
  11. 幂等：drain 续跑从镜像−磁盘推导（不重下）；scan 续跑从 cursor。
  12. 停止按钮（/queue stop）：`POST /queue {action:"stop"}` → `cache_stopped=true`，暂停**两条缓存路**（图片文本 + 视频）的后台消费；**手动下载（队首插队）与在线播放照走**（用户主动发起，不算后台缓存），浏览路照走；停止状态 `/queue` 的 `cache_stopped` 与 `roads` 字段可见，`action="start"` 恢复 `cache_stopped=false` 与后台消费。
- 向后兼容约束：queue.json v1 可读（Journal 保留）；v2 schema 不变；client.js 零改动；HTTP 契约返回体形状不变，仅 additive 响应头 `X-Tgview-Stale: 1` 与 `/queue` 冻结新 key。

### 4.1 测试覆盖映射

> 验收用例（用例会话写，tests/）+ 开发单元/Mock/E2E（任务单 §4）两层都覆盖每条不变量；测试会话验收按本节查覆盖。
> 2026-12-28 用例会话填入：11 条不变量与 REQ-7 §7 的 10 条验收标准均已映射。验收用例为文档承诺的验收契约测试，共 38 条；
> 当前 config.py/roads.py/app.py 尚未实现，其中 7 个验收文件收集期预期报 ModuleNotFoundError（config/roads/app），
> 其余 4 个验收文件（12 条用例）收集为绿；开发实现后由测试会话执行。「是否覆盖」列指两层用例是否已映射，非已执行通过。
> 开发测试文件名取各任务单 §4 预留名（归开发会话）；E2E 均标 `@pytest.mark.e2e` 且使用临时缓存目录（不碰 D:\dsh-tgview-cache），
> e2e marker 注册归 REQ-7-1-11（未注册前仅产生 PytestUnknownMarkWarning 警告）。
> **2026-12-28 缺口拍板同步注记（阿垚缺口拍板 2026-12-28）**：不变量 1/2/3/4/5/7/8 语义及新增不变量 12 已按 D1–D8 更新（下方第一列简述同步改写；右侧既有验收用例文件与函数引用保留未改，以便追踪原映射）。注意：既有验收用例中部分断言仍对应拍板前的旧行为——例如 `test_acceptance_mem_guard.py` 断言阈值触发自动重启（现 D6 为标记停 exit 87 + 不自动拉起）、`test_acceptance_roads_heal_contract.py::test_429_storm_backoff_and_circuit_breaker_pauses_isolated` 断言视频路 429 时浏览路不受影响地本地服务（现 D5 连续 10 次 429 为整服务干净停）、`test_acceptance_user_journey.py` 零缓存断言兼容 failed 哨兵（现 D8(g) 定为 `[]` + `X-Tgview-Stale: 1`）、`test_acceptance_config_and_factory.py` 第 4 连接测试注释含整进程停语义（现 D3 为停该槽那一路）、`tests/e2e/test_acceptance_watchdog.py` 仅覆盖无标记崩溃（D5/D7 的 exit 86 延时拉+封顶、exit 87 保持停尚无专测）、`test_acceptance_config_and_factory.py` 与 `test_acceptance_mem_guard.py` 按 6×1024³ 字节值或 50MB 字节值探测常量（与冻结的 `MEM_COMMIT_LIMIT_GIB=6` GiB 单位、`LOG_MAX_MB=50` 数值不匹配）、`test_acceptance_mem_guard.py` 把 GiB 常量误 monkeypatch 成字节大数等。**测试会话须先按 D1–D8 对齐/补充这些用例后再执行验收**（详细对齐清单由级联文档会话报告给 lead 转测试会话）。

| 不变量/失败用例 | 验收用例（文件::函数） | 开发测试（任务单 §4 命令） | 所属任务单 | 是否覆盖 |
|------------------|------------------------|----------------------------|------------|----------|
| 1 工厂唯一造连+3 单例终身持有+槽内换人；第 4 保险丝拒第 4 槽+大声告警+停该槽那一路（其余两路照跑） | `tests/tgview_api/test_acceptance_config_and_factory.py::test_fourth_connection_errors_and_stops_factory`<br>`tests/tgview_api/test_acceptance_config_and_factory.py::test_factory_creates_three_slots_and_reuses_singletons`<br>`tests/e2e/test_acceptance_user_journey.py::test_e2e_mixed_ui_and_download_load_never_creates_fourth_connection`<br>`tests/tgview_api/test_acceptance_static_guards.py::test_no_gentle_cache_references_in_source` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2）<br>`pytest tests/tgview_api/test_config.py`（K1） | REQ-7-1-K1/K2（端点接线 K7） | ✅已映射（待实现后执行） |
| 2 路连接死槽内换人退避重连+队列显式等待；浏览查新失败（miss）返本地 JSON 数组+响应头 X-Tgview-Stale: 1（零缓存返 []） | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_reconnect_backoff_curve_5_10_30_60_capped`<br>`tests/tgview_api/test_acceptance_roads_heal_contract.py::test_disconnected_road_queue_waits_visible_and_auto_resumes`<br>`tests/tgview_api/test_acceptance_browse_contract.py::test_browse_road_disconnected_serves_local_and_no_fourth_conn` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2） | REQ-7-1-K2 | ✅已映射（待实现后执行） |
| 3 查新超时(15s)→本地 JSON 数组+响应头 X-Tgview-Stale: 1（零缓存返 []+该头），队列继续 | `tests/tgview_api/test_acceptance_browse_contract.py::test_browse_check_new_timeout_15s_local_stale_and_queue_continues`<br>`tests/tgview_api/test_acceptance_browse_contract.py::test_browse_concurrent_ui_requests_in_flight_one_fifo` | `pytest tests/tgview_api/test_browse_road.py`（K3）<br>`pytest tests/tgview_api/test_endpoint_contract.py`（K7，additive 契约） | REQ-7-1-K3/K7 | ✅已映射（待实现后执行） |
| 4 任一路连续 10 次 429→整服务干净停+写 429 标记（exit 86）+中文通知；看门狗等 T+余量拉一次+30min 内停 2 回封顶；内存不棘轮 | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_429_storm_backoff_and_circuit_breaker_pauses_isolated`<br>`tests/e2e/test_acceptance_soak_and_perf.py::test_e2e_soak_two_channels_drain_commit_flat_no_429_storm`<br>`tests/tgview_api/test_acceptance_resource_caps.py::test_dl_locks_container_bounded` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2）<br>`pytest -m e2e tests/e2e/test_watchdog.py`（K8，429 标记延时拉/封顶/通知）<br>`pytest tests/tgview_api/test_resource_caps.py`（K9）<br>`pytest -m e2e` + soak harness（K11） | REQ-7-1-K2/K8/K9 + soak（K11） | ⚠️部分旧断言需按 D5 对齐（既有用例引用保留；429 整服务停与看门狗延时拉用例待对齐/补充） |
| 5 _Pipe 背压内存有界 | `tests/tgview_api/test_acceptance_resource_caps.py::test_pipe_backpressure_blocks_writer_when_client_paused` | `pytest tests/tgview_api/test_resource_caps.py`（K9） | REQ-7-1-K9 | ✅已映射（待实现后执行） |
| 6 路崩监督重启+续跑 | `tests/tgview_api/test_acceptance_roads_heal_contract.py::test_road_crash_supervisor_restarts_and_queue_continues` | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2） | REQ-7-1-K2 | ✅已映射（待实现后执行） |
| 7 看门狗统一规则：无标记崩溃杀干净再拉起（≤3/30min 到顶停+告警）；标记退出按标记（86 延时拉+封顶；87 保持停+告警） | `tests/e2e/test_acceptance_watchdog.py::test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts`<br>`tests/e2e/test_acceptance_watchdog.py::test_e2e_watchdog_pid_reuse_no_wrong_kill_and_healthy_no_action` | `pytest -m e2e tests/e2e/test_watchdog.py`（K8）<br>`pytest -m e2e`（K11） | REQ-7-1-K8 | ✅已映射（待实现后执行） |
| 8 内存超阈值（默认 6 GiB）→ 弹窗告警+标记停（exit 87，不自动重启）→ 人工/按钮启动后 phase 断点续跑 | `tests/tgview_api/test_acceptance_mem_guard.py::test_mem_guard_above_threshold_triggers_restart_and_phase_resume`<br>`tests/tgview_api/test_acceptance_mem_guard.py::test_mem_guard_below_6gb_threshold_no_restart` | `pytest tests/tgview_api/test_mem_guard.py`（K10） | REQ-7-1-K10 | ⚠️用例旧断言待按 D6 改为「标记停+告警+不自动拉起+再启动后 phase 续跑」（引用保留） |
| 9 插队硬砍+状态一致 | `tests/tgview_api/test_acceptance_video_imgtxt_routing.py::test_manual_download_preempts_hard_cut_deletes_part_and_state_valid`<br>`tests/tgview_api/test_acceptance_video_imgtxt_routing.py::test_online_stream_uses_video_road_connection_not_browse`<br>`tests/e2e/test_acceptance_user_journey.py::test_e2e_user_journey_browse_cache_download_play_state_and_restart` | `pytest tests/tgview_api/test_video_road.py`（K5）<br>`pytest -m e2e tests/e2e/test_video_preempt.py`（K5） | REQ-7-1-K5 | ✅已映射（待实现后执行；按①门定案硬砍） |
| 10 kill -9 phase 恢复 | `tests/tgview_api/test_acceptance_journal_recovery.py::test_hard_kill_process_mid_drain_recovers_without_redownload`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded` | `pytest tests/tgview_api/`（K6，含 test_executor.py 回归）<br>`pytest tests/tgview_api/test_imgtxt_road.py`（K4）<br>`pytest -m e2e`（K11 + soak） | REQ-7-1-K6 + soak（K11） | ✅已映射（部分用例基于现有 executor，收集已绿） |
| 11 drain/scan 幂等续跑 | `tests/tgview_api/test_acceptance_journal_recovery.py::test_scan_resume_from_cursor_and_idempotent_drain_mirror_minus_disk`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded`<br>`tests/tgview_api/test_acceptance_journal_recovery.py::test_v1_queue_json_backward_compatible_and_schema_preserved` | `pytest tests/tgview_api/`（K6）<br>`pytest tests/tgview_api/test_imgtxt_road.py`（K4） | REQ-7-1-K6 | ✅已映射（基于现有 executor 的用例收集已绿） |
| 12 /queue stop 只停两条缓存路后台消费，手动下载/在线播放/浏览照走，cache_stopped 可见 | （待测试会话补充专测；D2/D8(g) 拍板新增不变量） | `pytest tests/tgview_api/test_roads_factory.py tests/tgview_api/test_roads_heal.py`（K2）<br>`pytest tests/tgview_api/test_endpoint_contract.py`（K7，/queue 字段与 stop） | REQ-7-1-K2/K5/K7 | ⏳新增不变量，待测试会话补验收断言 |

#### 4.1.1 REQ-7 §7 十条验收标准 → 验收用例对照（用例会话补充）

| 验收标准（REQ-7 §7） | 验收用例（文件::函数，均在 tests/ 下） |
|----------------------|----------------------------------------|
| 1 连接数=3（3 单例终身持有、工厂唯一造连）；第 4 保险丝拒第 4 槽+告警+停该槽那一路（其余两路照跑） | `tgview_api/test_acceptance_config_and_factory.py::test_factory_creates_three_slots_and_reuses_singletons`；`tgview_api/test_acceptance_config_and_factory.py::test_fourth_connection_errors_and_stops_factory`；`e2e/test_acceptance_user_journey.py::test_e2e_mixed_ui_and_download_load_never_creates_fourth_connection` |
| 2 浏览在途=1；查新 15s 超时/失败→本地 JSON 数组+响应头 X-Tgview-Stale: 1（零缓存返 []+该头） | `tgview_api/test_acceptance_browse_contract.py::test_browse_concurrent_ui_requests_in_flight_one_fifo`；`tgview_api/test_acceptance_browse_contract.py::test_browse_check_new_timeout_15s_local_stale_and_queue_continues`；`tgview_api/test_acceptance_browse_contract.py::test_browse_fresh_check_merge_dedup_sorted_and_updates_mirror` |
| 3 插队规则（硬砍：删在跑未完成文件 .part 不转正）+ /queue stop 只停后台缓存 | `tgview_api/test_acceptance_video_imgtxt_routing.py::test_manual_download_preempts_hard_cut_deletes_part_and_state_valid`；`tgview_api/test_acceptance_video_imgtxt_routing.py::test_online_stream_uses_video_road_connection_not_browse` |
| 4 看门狗：无标记崩溃杀干净再拉（30min 内第 4 次停+告警）；标记退出按标记（86 等 T+余量拉+封顶，87 保持停） | `e2e/test_acceptance_watchdog.py::test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts`；`e2e/test_acceptance_watchdog.py::test_e2e_watchdog_pid_reuse_no_wrong_kill_and_healthy_no_action`（86/87 标记场景待测试会话补） |
| 5 commit > 6 GiB（6×1024³）→ 弹窗告警 + 标记停（exit 87，不自动重启）→ 人工/按钮启动后 phase 恢复不重扫不重下 | `tgview_api/test_acceptance_mem_guard.py::test_mem_guard_above_threshold_triggers_restart_and_phase_resume`；`tgview_api/test_acceptance_mem_guard.py::test_mem_guard_below_6gb_threshold_no_restart`；恢复面回归 `tgview_api/test_acceptance_journal_recovery.py::test_hard_kill_process_mid_drain_recovers_without_redownload`（mem_guard 两条断言待按 D6 改写） |
| 6 路自愈：路崩→监督重启+槽内换人退避自重连→队列续跑；任一路连续 10 次 429→整服务标记停 | `tgview_api/test_acceptance_roads_heal_contract.py::test_road_crash_supervisor_restarts_and_queue_continues`；`tgview_api/test_acceptance_roads_heal_contract.py::test_reconnect_backoff_curve_5_10_30_60_capped`（另 429 隔离用例需按 D5 改写为整服务停） |
| 7 soak 正式放行 = 2 频道全排水+topics 相（24h 可选）：commit 尾窗均值≤首窗均值+256MB 且不单调增长 + 断连 ≤60/24h 等效 + 零 429 风暴 | `e2e/test_acceptance_soak_and_perf.py::test_e2e_soak_two_channels_drain_commit_flat_no_429_storm` |
| 8 C5 吞吐改前（b772a70 基线、分片 16）/改后（分片 4）实测留档，≥3 MB/s 仅参考线 | `e2e/test_acceptance_soak_and_perf.py::test_e2e_c5_video_throughput_shard4_record_and_optional_threshold`；`tgview_api/test_acceptance_video_imgtxt_routing.py::test_video_download_part_concurrency_at_most_four` |
| 9 数据保全：状态文件快照 diff 无破坏性变更 | `e2e/test_acceptance_user_journey.py::test_e2e_user_journey_browse_cache_download_play_state_and_restart`；`tgview_api/test_acceptance_journal_recovery.py::test_v1_queue_json_backward_compatible_and_schema_preserved`；`tgview_api/test_acceptance_journal_recovery.py::test_kill_during_drain_no_rescan_and_promoted_not_redownloaded` |
| 10 容器上限/_Pipe 背压/日志轮转/bulk 增量 | `tgview_api/test_acceptance_resource_caps.py::test_dl_locks_container_bounded`；`tgview_api/test_acceptance_resource_caps.py::test_fills_entries_released_after_stream_finish`；`tgview_api/test_acceptance_resource_caps.py::test_pipe_backpressure_blocks_writer_when_client_paused`；`tgview_api/test_acceptance_resource_caps.py::test_log_rotation_50mb_and_keep_3`；`tgview_api/test_acceptance_resource_caps.py::test_bulk_index_incremental_no_full_rescan_no_missed_change` |

> 公共辅助（非测试文件，不占开发测试名）：`tests/tgview_api/_acceptance_support.py`（假 TG 客户端、临时 TGVIEW_CACHE 隔离、
> 未冻结内部符号候选适配表 CANDIDATES）。用例编写中发现的文档歧义/未冻结项已汇总回报用例会话报告，交阿垚决策。

## 5. 对现有功能的影响评估（必填）

| 受影响的现有功能/页面/接口 | 影响类型（行为变化/可能回归/无影响） | 评估依据（代码位置/调用链） | 缓解措施 |
|---|---|---|---|
| 浏览端点（/dialogs /messages /channel /avatar /thread /topics） | 行为变化（查新内联合并替代后台刷新；+响应头 `X-Tgview-Stale: 1` additive；零缓存查新失败返空列表不发 failed 哨兵） | app.py 浏览端点（替代旧 server.py do_GET）→ 浏览路 | 契约冻结返回体形状 + additive 响应头；逐端点以现有契约为基线；回归清单 |
| /stream 在线播放 | 行为变化（取块走视频路+插队；背压） | server.py /stream → 视频路 | 契约稳定（响应形状同）；回归播放+翻页 |
| 缓存队列/下载/预抓 | 行为变化（5 worker 解散→路队列；分片 16→4；插队硬砍） | executor client_factory + _worker_main 解散 | Journal/Supervisor/统一执行器保留；断点续跑回归（kill -9） |
| /queue 控制（pause/stop/start/cancel/retry/rescan） | 行为变化（stop 只停图片文本+视频后台缓存消费，手动下载/在线播放/浏览照走；snapshot 新增冻结字段 roads/watchdog/cache_stopped） | app.py /queue 端点（替代旧 do_POST 分支）派调度/监督 | 控制全路径有界回归（REQ-1 FR-4 模式）；字段 key 与枚举冻结断言 |
| 镜像读写 / bulk 索引 / streams | 可能回归（bulk 增量；镜像不变） | _bulk_index_build / _mirror_save | 增量正确性回归；镜像不变 |
| 看门狗（index.js） | 行为变化（探端口+无限拉起 → 标记感知：无标记崩溃杀干净再拉+封顶；86 延时拉+封顶；87 保持停+告警按钮；中文通知 logger+im） | index.js + halt_reason.json + server.pid | 杀干净序列回归（kill ×4）+ 86/87 标记停与告警通道 E2E |
| 内存自保护（服务内部） | 行为变化（由阈值自动重启改为：DSH 弹窗告警 + 标记停 exit 87 + 人工/按钮启动 + phase 续跑） | 服务内存自监控 → halt_reason.json → index.js 保持停与通知卡 | 阈值触发（默认 6 GiB）不自动拉起断言 + 再启动断点续跑回归 |

- 明确不受影响的部分（防止误伤）：client.js（零改动）；Journal/Supervisor/download_media_unified（保留）；session 复用；代理探测（detect_proxy）；缓存目录；状态文件 schema。
- 回归验证重点（改完优先回归哪些现有功能）：浏览翻页/镜像命中/`X-Tgview-Stale: 1` 响应头与零缓存 `[]`；缓存扫描断点续跑；下载插队硬砍与 /queue stop 边界（手动下载/播放照走）；播放+翻页响应；看门狗杀干净与 86/87 标记分支；内存标记停告警与人工/按钮启动后 phase 续跑；soak commit 曲线。

### 5.1 性能影响（必填）

- 耗时预期变化：浏览镜像命中 P95 ≤500ms（不变）；浏览查新在线 ≤15s 封顶 / 正常 P95 ≤3s（内联查新替代后台刷新——新鲜度换延迟，阿垚选新鲜度）；缓存扫描单页 ≤10s（不变）；视频缓存单文件吞吐 ≥3 MB/s **仅作参考线**（分片 4 vs 基线分片 16 有下降预期，实测值留档，过不过阿垚验收时定）。
- CPU/内存预期变化：常驻 commit 稳态 ≤2 GB（vs 旧风暴 31.5 GB——治愈）；硬顶 6 GiB（= 6×1024³ 字节，`MEM_COMMIT_LIMIT_GIB=6`）触发告警 + 标记停（不自动重启）；CPU 常态 <10% 单核、排水峰值 ≤50%。
- 测量方式与放行口径（D8(f)）：
  - **soak 正式放行 = 2 频道全排水 + topics 相**（≥24h 连续 soak 为**可选加测**，不作放行硬门槛）；commit 容差 **256 MB**（尾窗均值 ≤ 首窗均值 + 256MB，且全程曲线不单调增长）；连接断连计数 **≤60 次/24h 等效**（短于 24h 的测试窗按 24h 等效口径折算记录，上限不超 60/24h）；零 429 风暴。
  - **C5**：改前基线在 **`b772a70`（硬切前 commit，分片 16）** 实测，改后分片 4 实测，两次实测值与对比一并留档；≥3 MB/s 只作参考线（过不过阿垚验收时定）；测不了说明原因（不许"感觉"）。

## 6. 扩展点与禁止项

- 允许扩展的位置：路内任务类型（队列任务 kind）；config 模块常量；additive 响应字段。
- 不得破坏的抽象/契约：HTTP 契约（冻结，仅 additive）；Journal phase 状态机；download_media_unified 标准；client.js 零改动；状态文件 schema。
- 禁止绕行加 flag 的位置：深层函数静默 fallback / `try/except: pass` 掩盖契约冲突（REQ-1 规则保留）；工厂以外的任何 `TelegramClient` 建连路径与第 4 个活连接；无界队列重新引入；内存超阈值自动重启/execv 自拉起；零缓存查新失败返回 failed 哨兵或破坏 `/messages` JSON 数组形状。

## 7. 涉及文件与环境影响

### 7.1 涉及文件

- 新增文件：`tgview_api/app.py`（FastAPI app + 端点）、`tgview_api/roads.py`（连接工厂 + 路线程框架）、`tgview_api/config.py`（常量集中）；`tests/` 对应单测/Mock/E2E。
- 修改文件：`tgview_api/server.py`（改薄入口：读配置 + 起 uvicorn；拆旧连接层杂工管道/旧内嵌 `_Pipe`/`do_GET`/`do_POST`/`ThreadingHTTPServer`，保留或挂接容器上限与 bulk 增量工具）、`tgview_api/app.py`（同时承载冻结的 `_Pipe` 类与 64 块背压）、`tgview_api/roads.py`（`ConnectionFactory` + 三路 + 429 连续计数触发）、`tgview_api/executor.py`（**只改 client_factory 注入按路从工厂取**，Journal/Supervisor/统一执行器内部不动）、`index.js`（看门狗重写：标记/无标记分支、86 延时拉与封顶、87 保持停与启动按钮、DSH logger+im 中文通知、`server-auto.log` 拉起切分）、`pyproject.toml`/`pytest.ini`（e2e marker）。
- 删除文件：`tgview_api/gentle_cache.py`（另删 `server.py` 内旧 `get_client` 断线重建、5 worker、`_PREFETCH`/`_PF_PENDING`、60s 全量 walk、stdlib HTTP 类，详见 §3.2.1）。
- 依赖变更：+fastapi、+uvicorn（锁版本）；pytest（已有）+ e2e marker。

### 7.2 环境与部署影响

- 影响的环境（本地开发 / ECS 生产 / 其他）：仅本地（个人工具，DSH 插件）。
- 部署方式：验收通过后启用插件（include:dsh-tgview）→ 新服务起；无灰度（硬切换，阿垚定案）。
- 是否需要灰度或特性开关：否。
- 发布步骤简述：验收通过 → 启用插件 → P0 冒烟（面板能开/浏览能翻/缓存能下）→ P1 功能（下载/播放/看门狗/自保护）→ P2 数据（状态文件/缓存完好）→ REQ-1-1-5 子分组相收尾恢复。

## 8. 风险评估与应对

### 8.1 风险点

- ~40 端点重写回归风险 → 契约冻结 + 逐端点以现有契约为基线 + 回归清单（§5）。
- 代理仍限流 → 各路串行 + 分片 4 + 在途 1 压低请求总量；若仍触发 429，按 D5 连续 10 次整服务干净停 + 看门狗等 T+余量拉一次 + 30min 内停 2 回封顶停手，避免风暴自激；soak 验证（验收 7）。
- 吞吐下降（分片 16→4）→ 阿垚原意「慢慢抓」；C5 在 `b772a70` 基线与分片 4 实测留档（≥3 MB/s 仅参考线）。
- FastAPI 新依赖 → 锁版本；环境重装有破坏性风险（dependencies.md 已知风险，锁版本缓解）。
- 3 连接共 session msg_id 失序 → 较 6 条减半；telethon 重试 + 槽内换人退避兜底。
- 内存超阈值标记停后服务不可用 → 显式 DSH 弹窗告警（带「重新启动服务」按钮）+ phase 断点续跑（进度不丢），由人工决定何时恢复而非反复自动重启。
- 看门狗封顶停需人工介入 → 显式告警（面板+日志）。

### 8.2 回滚预案（必填）

- 代码回滚：git revert（一任务一 commit，逐 commit 可回）；入口/模块边界一刀切，回滚锚点 = **REQ-7 开发起始 commit**（本 REQ 级联提交：旧实现完整态、含 REQ-1 夜间修复；非 b7f4be9——那在夜间修复之前）+ 新模块删除。
- 数据回滚：切换前状态文件快照恢复（schema 不变，旧代码可读新状态文件）；生产写操作前备份（快照即备份）。

### 8.3 降级策略

- 浏览降级：代理坏时查新失败/超时 → 返回本地镜像 JSON 数组 + 响应头 `X-Tgview-Stale: 1`（零缓存返 `[]` + 该头，浏览仍可用且不触发 client.js 无限重试）。
- 缓存降级：用户 `/queue stop` 只暂停两条缓存路后台消费（手动下载/在线播放/浏览照走）；单路短时 429 退避（未达连续 10 次）期间该路 `circuit_open`；任一路连续 10 次 429 则整服务 429 标记停交看门狗延时拉。
- 服务降级：看门狗到顶停（崩溃 30min 第 4 次死，或 30min 内 2 次 429 停）/ 内存标记停 → 显式告警 + 保持停等人工介入（个人工具可接受）。

### 8.4 安全落实

- session.txt 不落日志/不打印（PII/密钥）；日志不含会话内容。
- HTTP 仅绑 127.0.0.1（不对外）。
- 日志轮转上限（单文件 ≤50 MB、保留 ≤3 份）。

### 8.5 可观测性

- 关键日志点（级别/格式按 project-policy 日志规范）：路验连结果、槽内换人重连事件、429 连续计数与 circuit_open 进出、429 标记停（exit 86）与 T 值、第 4 连接保险丝告警（ERROR + 通知）、内存标记停（exit 87）与 commit 阈值触发、看门狗分支决策（拉起/延时拉/保持停/到顶停手）（INFO/WARN/ERROR）。
- 上线后怎么发现问题：面板 /queue 显式态（`roads`/`watchdog`/`cache_stopped` 及 commit 等字段）+ Python 自管轮转日志与 server-auto.log（50MB×3 备份 / 拉起切分）grep + DSH 中文通知（logger + im）+ Argus 宿主内存监控；级联回归触发见 §5 回归重点。

### 8.6 技术债登记

| 欠下的债 | 为什么欠 | 偿还条件（什么时候还） |
|----------|----------|------------------------|
| 浏览过期响应头 `X-Tgview-Stale: 1` 在 client.js 上的 UI 展示未做 | client.js 零改动目标（本期不动 client.js，忽略该头） | UI 需要展示过期时（下一需求） |
| bulk 增量重建初版（mtime 检查） | 快速治愈 | 增量漏变更时（bug 单） |
| 看门狗封顶停需人工介入 | 显式告警够用（个人工具） | 需要自动恢复时 |

## 9. 关联任务预估

②设计确认后拆解（预估 10~12 个任务）：config 模块 / 连接工厂+路线程框架 / 浏览路（查新合并+在途1+_stale）/ 图片文本路（扫描+图片+视频登记）/ 视频路（分片4+插队硬砍+播放）/ executor 注入改+Journal 回归 / FastAPI 端点迁移（契约冻结）+ server.py 薄入口 / index.js 看门狗降级 / 资源收口（app.py _Pipe 背压+容器上限+日志轮转+bulk 增量）/ 内存自保护（告警+标记停 exit 87+人工/按钮启动）/ gentle_cache 删除 / E2E+soak 装置。

## 10. 状态

- 设计状态：✅已确认（2026-12-28 门②通过，阿垚「确认通过」；含 5 个代拟设计点认可：模块布局 / _stale additive / bulk mtime 增量 / 降级策略 / 任务预估）
  （完成标准自检：§4 不变量与失败用例 ✓ + §4.1 覆盖映射 ✓ + §5 影响评估表 ✓ + §5.1 性能影响 ✓ + §8.2 回滚预案 ✓ + §3.7 横切关注点清单 ✓ + §3.1 决策表 ✓；§3.3.1 迁移方案=无 schema 变更已写「无」✓）

## 设计变更记录

| 日期 | 改了什么 | 基于什么（来源编号） | 关联回归 |
|------|----------|--------------|----------|
| 2026-12-28 | REQ-7-1 初稿落盘 | 阿垚①门定案 + 口述（REQ-7 §1）+ BUG-2 | — |
| 2026-12-28 | ②设计确认通过（5 个代拟设计点认可：模块布局 / _stale additive / bulk mtime 增量 / 降级策略 / 任务预估）；进任务拆解 | 阿垚②确认 2026-12-28 | — |
| 2026-12-28 | §4.1 覆盖映射填全（验收用例已写，用例会话） | 用例会话 | — |
| 2026-12-28 | 缺口拍板 D1–D8 级联：_stale 定为响应头 X-Tgview-Stale: 1（/messages 恒 JSON 数组、零缓存返 [] 不发 failed 哨兵）；stop 只停两条缓存路后台消费+ /queue 冻结 roads/watchdog/cache_stopped 字段枚举；ConnectionFactory 3 单例+唯一造连+槽内换人+第 4 保险丝停该槽那一路；§3.2.1 增 D4 删/留清单并同步 §3.1/§7.1（_Pipe 放 app.py）；429 连续 10 次整服务干净停（exit 86）与 T 规则、看门狗统一标记规则与中文通知（logger+im）、halt_reason.json 与退出码 86/87 冻结；内存改为超 6 GiB 告警+标记停 exit 87+人工/按钮启动（不自动重启、phase 续跑）；新增 §3.8 符号与配置冻结表及上限/日志轮转分工；§5.1 soak 与 C5 放行口径（2 频道+topics、256MB、断连 ≤60/24h 等效；b772a70 基线、≥3MB/s 参考线）；§4 不变量 1–8 改写+新增 12、§4.1 标签与注记同步（用例引用未改，标出需测试会话对齐的旧断言） | 阿垚缺口拍板 2026-12-28 | — |
| 2026-12-28 | 级联收尾（lead 拍板 4 项）：在线并发流常量定名 `STREAM_MAX_CONCURRENCY=2`、新增 `WATCHDOG_429_RETRY_MARGIN_S=5`（看门狗 429 延时拉余量）入 §3.8；K3 白名单收紧（不碰 app.py，响应头映射与断言归 K7）；§8.2 回滚锚点修掉过期 b7f4be9 → REQ-7 开发起始 commit（含夜间修复）；circuit_open 口径维持（未达阈值短暂退避态） | 阿垚缺口拍板收尾 2026-12-28 | — |
