# BUG-2【严重·待解决】桥接服务异常风暴导致 Python 堆水位涨至 31.6 GB，提交内存耗尽整机额度

> **文档状态**：2026-12-28 修订。§2 根因已按日志全量统计更正；§6 为**待定方案（未经评估、未批准，需按 it-workflow 规范重新评估）**。
> 2026-12-28 17:3x 更新：阿垚指令「走 REQ-7 的需求」——修复方案已收敛为 **REQ-7**（docs/requirements/REQ-7.md）；§6 待定方案由 REQ-7 收敛结果取代；本单保留为触发与根因记录，REQ-7 验收通过后关闭。

## 1. 问题描述

- **严重级别**：🔴 严重（导致整机提交内存 99.1%，系统报内存不足；服务已被强制停机，未修复前不可重启）
- **状态**：🔴 待解决（仅止血停机，代码未修）
- **现象**：2026-12-28 13:36，整机物理内存 64 GB 已用 56.6 GB（87.2%），可用 8.3 GB；**提交内存 126.5 / 127.6 GB（99.1%）**。占用大头是 `dsh_telegram\tgview_api\server.py` 的 Python 进程（PID 31480）：提交 31,632.3 MiB、私有字节 31,632.3 MiB，而实际常驻物理内存（working set）仅 818.8 MiB。
- **触发方式**：非单次操作触发，服务长期运行后累积；Argus 历史显示 2026-12-28 09:13–09:53 高内存事件中该进程占 84.1%，物理内存峰值 95.7%。
- **关联需求**：REQ-1（缓存功能执行核心重构，连接层与执行核心资源治理）/ REQ-6（离线缓存）/ REQ-7（连接层与架构治理——修复方案收敛于 2026-12-28，docs/requirements/REQ-7.md，本单为其触发记录）
- **报告**：阿垚 2026-12-28（"现在内存又不够了"→"这是这个插件的缓存服务吧？缓存服务不应该落盘吗？"→"记录一个严重 bug，待解决的严重 bug……我现在暂时不修，先让它停下来，把工作流程、工作规范整理好之后按规范走"）

## 2. 根因分析

### 2.1 已验证事实（内存侧）

1. **缓存确实落盘，31.6 GB 不是缓存内容**：`D:\dsh-tgview-cache` 下 `bulk` 106.8 GB、`streams` 2.5 GB、`trash` 0.31 GB、`mirror` 0.03 GB；最大镜像 JSON 仅 1.8 MB（上限 `CACHE_CAP_BYTES = 200 GB`）。进程常驻物理内存仅 0.8 GB。
2. **31.5 GB 是 CPython pymalloc 堆 arena**：用 `NtQueryVirtualMemory` 扫描 PID 31480 地址空间，`MEM_PRIVATE / PAGE_READWRITE` 合计 31,568.4 MiB，由 **31,361 个约 1.000 MiB 的块**构成，无单个超大分配；抽样读取块头为标准 CPython `pool_header`（`ref.count=255`、`freeblock=NULL`、`nextpool/prevpool` 自指、`arenaindex=1113`、`szidx=3`、`maxnextoffset=0x3FC0`）。CPython 在 Windows 上按 1 MiB arena 向系统申请堆，**只要 arena 内还有 1 个 pool 被长命对象钉住，整个 arena 就不能归还系统**，因此 commit 只涨不跌。

### 2.2 已验证事实（错误分布，2026-12-28 全量统计更正）

`D:\dsh-tgview-cache\server-auto.log`（73,618,332 字节，追加模式，共 54 次启动）按**去重后的行类型**统计：

| 错误 | 次数 | 来源判定 |
|---|---|---|
| `Invalid buffer Invalid response buffer (HTTP code 429)` | **547,231** | **本地代理限流**（见 2.3） |
| `Server closed the connection: 0 bytes read on a total of 1 expected bytes` | 294,090 | 连接被掐 |
| `Server closed the connection: [WinError 64]` | 39,630 | 连接被掐 |
| `Telegram is having internal issues ServerError: RPCError -500: No workers running` | 23,577 | Telegram 服务器侧过载 |
| `Telegram is having internal issues MsgidDecreaseRetryError` | 11,730 | msg_id 失序（同 session 多连接） |
| `readexactly() called while another coroutine is already waiting for incoming data` | 6,313 | 单连接并发读冲突 |
| `Traceback` | 6,583 | — |
| **Telegram `FLOOD_WAIT` / `SLOW_MODE_WAIT`** | **0** | **Telegram 侧从未限流** |

### 2.3 主因更正：429 来自本地代理，不是 Telegram

**本节更正本文件 2026-12-28 13:56 初版的结论**——初版把"同 session 多连接导致 msg_id 失序"当主因，实测其仅 11,730 次，代理 429 为其 **47 倍**，判定为次因。

证据链：

1. 日志中 Telegram 自身的 `FLOOD_WAIT` / `SLOW_MODE_WAIT` **出现 0 次**，账号在 Telegram 侧未被限流；
2. 错误文本为 `HTTP code 429`——HTTP 是网页/代理协议语言，MTProto 协议中不存在 HTTP 状态码。telethon 侧对应 `errors/common.py` 的 `InvalidBufferError`（L45–59，收到 4 字节 payload 时按负数解析为 HTTP code），抛出点为 `network/mtprotostate.py` L158 与 `network/connection/tcpfull.py` L39/L44；
3. 系统代理处于启用状态：注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` → `ProxyEnable=1`、`ProxyServer=127.0.0.1:7897`，监听进程为 `CokeCloudCore.exe`（`C:\Program Files\CokeCloud\resources\native\core\CokeCloudCore.exe`）；
4. `server.py:detect_proxy()`（L1944–1963）读取该注册表键并返回 `("socks5", host, port, True)`，`get_client()`（L1985–1988）与 `_worker_main()`（L1632）建连时全部传入，**所有 Telegram 流量均经该代理**。

触发机制：代理限的是**请求速率/并发数**，不是带宽。现状为 6 条连接 × 5 路 worker × 16 路分片并发，瞬时大量小请求挤过单一代理端口 → 代理返回 HTTP 429。

> 阿垚 2026-12-28 补充观察：同一条 VPN 线路下载大模型可达 20 MB/s，不触发限流。这与本结论不矛盾——大模型下载是少数几个大连接持续传输（带宽高、请求数少），与本场景（请求数巨大）受限维度不同。

### 2.4 已验证事实（内存放大路径）

1. **在线流解耦队列无上限（主要放大路径）**：`server.py` L3267–3312 的 `_Pipe` 类，`self._q = _queue.Queue()`（L3277）**未设 maxsize**；`write()`（L3283–3285）仅入队即返回，**无背压**；消费线程 `_run`（L3287–3300）执行 `self.h.wfile.write(data)`，客户端暂停/seek 使 TCP 窗口关闭时阻塞。取数侧 `_stream_parallel_head()`（L1498–1555，16 路并行）经 `call(..., timeout=900)`（L3315）继续全速下载，**剩余整个视频以 256 KB/块堆积进内存队列**。缓存目录内最大视频 1.9 GB，`ThreadingHTTPServer` 下多路流叠加。`drain(timeout=60)`（L3302–3310）超时仅放弃等待，数据仍滞留队列。
2. **镜像整份读写**：`_mirror_load()` / `_mirror_save()`（L81–96）每次 `/messages` 请求整份 `json.load`（最大 1.8 MB / 约 3000 行 dict），写回时整份 `json.dump`；`_maybe_prefetch()`（L1168）在 `_PQ_LOCK` 锁内调用 `_mirror_load`。
3. **bulk 索引 60 秒全量重建**：`_bulk_index_build()`（L629–678）+ `_bulk_index_refresh_loop()`（L681–687）每次 `os.walk` 106.8 GB 目录重建约 3.3 万条索引，全新 dict 替换旧 dict。
4. **只增不删的容器**：`_FILLS`（L2296 写入、L2438 读取、L2441 写入，**全代码无删除**——每播一个视频留一个 dict + Event）、`_DL_LOCKS`（L209 写入、L217 写入，无删除）、`_SKIP`（L1401）。
5. **worker 事件循环反复重建**：`_worker()`（L1821–1829）循环 `asyncio.run(_worker_main())`，`_worker_main` 抛异常即销毁 loop 重建，但 `cl` 未 disconnect；telethon 客户端对象图存在循环引用，GC 回收滞后，session 实体缓存与传输缓冲堆积。

> **更正**：初版称 `executor.py` 的 `self._logs` 无上限，**该说法错误**——实为 `deque(maxlen=300)`（executor.py L798），有界。

### 2.5 已验证事实（连接与线程模型）

1. **6 条连接共用同一 session**：`SKILL_SESSION = C:\Users\Yaojie\.dsh\skills\tg-download\session.txt` 同时被 `get_client()`（L1966–1990，主客户端）、`_worker_main()`（L1624–1660，`WORKERS = 5`（L412）各建独立 loop + 独立 client）、`gentle_cache.py`（L330–335，独立进程，日常已停用）读取建连。
2. **断线即销毁重建，无退避无熔断**：`get_client()` 在 `_client.is_connected()` 为 False 时立即 `disconnect()` 旧客户端、读 session 文件、新建客户端并 `connect()`（L1969–1990）；`_worker_main` 失败仅 `sleep(5)` 重试（L1659）。
3. **浏览动作会拉起连接**：`do_GET` 中调用 `get_client()` 的入口包括 `/filters`（L2479）、`/dialogs`（L2509 后台线程、L2522）、`/channel`（L2557）、`/messages`（L2577，打开频道与上滚翻页均走此路径）、`/avatar`（L2955）、`/thread`（L2983）、`/stream`（L3243）。连接被代理掐断后，下一次任意浏览请求即新建一条连接。
4. **浏览动作会起临时线程**：`_bg_dialogs`（L2519）、`_refresh_in_bg`（L2727）、`_pf_job`（L1176）、`_pfjob_videos`（L1189）、`_fill_stream_cache`（L2446）、`_Pipe._run`（L3279）。

### 2.6 根因链小结

代理限流（主因，547,231 次 429）与同 session 多连接 msg_id 失序（次因，11,730 次）共同造成持续断连重连风暴 → 每次断连/重连/重试产生异常对象、traceback、日志行、加解密与网络缓冲等海量短命 Python 对象 → 叠加在线流无界队列（2.4-1）的 GB 级堆积 → pymalloc 水位被顶至 31,361 个 1 MiB arena → 长命对象（全局 dict、泄漏 client、session 缓存）钉住 arena，空 arena 不归还 OS → commit 永久滞留 31.5 GB，而物理常驻仅 0.8 GB → Windows 按 commit 计额度，整机提交内存 99.1%。

> 仍属推断的部分：各放大路径对 31.5 GB 的**具体贡献比例**未经 `tracemalloc` 或分段复现量化，待按规范立项后测定。

## 3. 影响范围

- 整机提交内存耗尽（99.1%），其他程序随时可能报内存不足；物理内存可用量从常态 15+ GB 压到 8.3 GB；
- TG 面板桥接服务已停用，Telegram 复刻面板当前不可用；
- 磁盘缓存与状态文件完好无损，无数据丢失。

## 4. 当前止血处置（2026-12-28 13:48–13:53）

1. 禁用 DSH 插件 `include:dsh-tgview`（`plugin_manager set_plugin enabled=false`），触发 `index.js` 中 `ctx.effect` cleanup → `clearInterval(t)`，停掉 60 秒看门狗，防止服务被自动拉起；
2. `Stop-Process -Id 31480 -Force` 终止桥接服务；
3. 复查：超过一个看门狗周期后 127.0.0.1:35999 无监听、无 `server.py` 进程复活；
4. 内存回血实测：

   | 指标 | 停机前 | 停机后 |
   |---|---|---|
   | 提交内存 | 126.5 / 127.6 GB（99.1%） | 94.0 / 117.8 GB |
   | 物理内存已用 | 56.6 GB（87.2%） | 49.9 GB（76.8%） |
   | 可用物理内存 | 8.3 GB | 15.0 GB |

> **当前状态约束**：`include:dsh-tgview` 保持禁用。在 BUG-2 修复并按规范验收通过前，**不得重新启用插件或手动拉起 `server.py`**。

## 5. 遗留待办（本轮梳理发现，未实施）

以下为梳理过程中发现的、与主因相关的结构性缺口，**均未实施**，是否纳入范围由后续评估决定：

1. `_FILLS` / `_DL_LOCKS` / `_SKIP` 无上限（2.4-4）；
2. `server-auto.log` 无限追加（73 MB）、telethon 断连日志无降噪；
3. `index.js` 看门狗仅探测端口，无启动次数 / 提交内存上限熔断，导致异常服务被反复拉起（日志记录 54 次启动）；
4. 镜像整份 JSON 读写、bulk 索引 60 秒全量重建（2.4-2、2.4-3）；
5. `get_client()` 断线重建无退避无熔断（2.5-2）。

## 6. 待定方案：单进程三连接模型（⚠️ 未评估 / 未批准 / 需重新评估）

> **状态：待定。** 本节为 2026-12-28 与阿垚口头收敛的初步设想，**未经 it-workflow 规范的需求收敛、方案设计、风险评估与评审**，不构成实施依据。阿垚已明确：后续新开会话，由 it-workflow 技能重新评估。评估时应把本节当作**输入素材**而非结论，并可整体推翻。

### 6.1 阿垚的原始设计意图（2026-12-28 口述）

- 自始至终**只有 1 个进程**；
- 缓存工作**串行**：一个帖子的文字图片缓存完，再进入下一个帖子；视频同理，一个一个慢慢抓；
- **永远不许有第三条连接**（缓存侧）；
- 浏览界面切换频道、切换分组、上下滚动，**不应拉起新的客户端或连接**；
- 缓存应可作为独立的事情运行。

### 6.2 收敛后的架构设想

```
1 个进程
├─ 连接 1：缓存 文本+图片   （串行，一个帖子完再下一个）
├─ 连接 2：缓存 视频        （串行，一个一个慢慢抓；单文件分片并发 4）
└─ 连接 3：浏览              （可多线程，但复用这同一个客户端，绝不多开）
```

浏览逻辑：

1. 已缓存的帖子 → 走本地缓存；
2. 未缓存的帖子 → 走连接 3 线上获取；
3. 浏览时顺带把文本、图片抓下来落盘；
4. 手动刷新频道 / 频道内小组 → 走连接 3。

### 6.3 已拍板参数（阿垚 2026-12-28）

| 项 | 决定 |
|---|---|
| 视频单文件分片并发 | **4**（现状 16） |
| 浏览连接 | **独立第 3 条**（不与缓存文本图片共用） |
| 代理限流配置 | **不调整**（`C:\Users\Yaojie\AppData\Roaming\CokeCloud\config.runtime.yaml`），靠降并发解决 |

### 6.4 评估时必须回答的问题（尚未回答）

1. 三条连接仍共用同一 session，msg_id 失序（2.2 次因）不会彻底消失，是否可接受？是否应进一步收敛为 2 条（浏览复用文本图片连接）？
2. 视频串行 + 分片并发 4，缓存吞吐下降多少？是否满足使用预期？
3. 浏览走连接 3 线上获取时，与两条缓存连接共享代理配额，是否仍会触发 429？是否需要统一的请求速率控制？
4. 单进程长跑的 pymalloc 碎片问题（2.1-2）在本方案下仍未解决——本方案降低峰值但未消除"空 arena 不归还"，是否需要进程级内存阈值轮换？
5. 断线重连退避、异常熔断、日志轮转、宿主看门狗护栏（§5）是否纳入本方案范围？
6. 现状 106.8 GB bulk / 2.5 GB streams / mirror 等数据与 queue.json v2 状态如何无损迁移到新模型？

## 7. 状态

- 🔴 待解决（严重；已止血停机，代码未修）
- §6 方案为**待定**，需按 it-workflow 规范重新评估后方可立项
