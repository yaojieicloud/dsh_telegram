# 需求总览

## 项目目标

把 Telegram 的核心浏览体验复刻进 DSH 侧栏：分组、频道列表、消息流、媒体查看/播放/下载，配一套本地缓存体系（镜像/缩略图/流缓存/批量归档），纯只读消费端，无输入框。

## 功能模块

| 模块 | 描述 | 关联需求 |
|------|------|----------|
| 分组与会话列表 | dialog filters + dialogs，未读/置顶/搜索/封禁标记，本地快照秒开 | REQ-2 |
| 消息流 | 主消息流 + 论坛话题，向上无限滚、滚动位置恢复、本地已读水位、评论线程、t.me 链接内联展开 | REQ-3 |
| 媒体渲染与查看播放 | 视频卡/相册瀑布流/全屏查看器/内联播放/VLC/在线流（渐进式+seek 填充） | REQ-4 |
| 下载 | 并行分片下载（16 路 `_download_parallel`，体量上限 + 完验）、下载面板（过滤/重试/定位/回收站）、任务持久化 | REQ-5 |
| 离线缓存 | bulk 归档/缓存队列（executor.py phase 状态机 + 水位断点恢复 + Supervisor 监督）/预抓（统一走 `download_media_unified`）/缓存管理面板/scope+banned 闸门 | REQ-6（执行核心已由 REQ-1 重造落地；验收实测收尾中） |
| P3 追剧 | 频道更新 watcher / 收藏匹配 / 网盘转存 / 收藏管理 UI | 未立项（docs/p3-design-proposal.md，待拍板） |

## 非功能约束

- 性能：镜像优先 + 后台短超时刷新（stale-while-revalidate）；并行分片下载（实测 111MB 约 7s vs 单路 97s）；流缓存 LRU 上限 200GB
- 可靠性：单实例互斥、原子写（tmp+replace）、Supervisor 线程级死表（默认 300s 不经 asyncio loop）与收尸放行、`download_media_unified` 统一落盘标准（队列排水与预抓：.part→体量上限→120s idle 看门狗→校验→原子转正）、phase/水位断点恢复
- 兼容：DSH 宿主插件 API（web 平台）、Python 3.13、tg-download session 复用（仅 session 文件，不调 tg-download 脚本）；HTTP API 契约逐字节兼容、client.js 零改动
- 隐私：只绑定 127.0.0.1；已读状态仅存本地不同步 TG 服务器

## 当前状态

- 需求总数：6（1 重构 + 5 已实现逆向归档）
- 进行中：REQ-1 缓存功能执行核心重构——已过确认门并落地切换新核心（`tgview_api/executor.py`：Journal `phase` 状态机 queue.json v2、每条目 `_ItemSupervisor` 监督、统一执行器 `download_media_unified`；server.py 旧 `_queue_*`/`_q_walk` 调度执行族已删，保留 5 路 `_worker_main` worker 池）。真频道验收 REQ-1-1-5 **实测进行中**：排水相 kill -9 恢复（不重扫/不重下）、暂停/停止/启动控制链、心跳停滞 303s 监督判死放行已获实证，**子分组（topics）相全流程实测进行中**
- 已归档：REQ-2 ~ REQ-6（现状基线；其中 REQ-6/REQ-6-1 已按 REQ-1 §9 级联同步清单更新为新执行核心现状）
- 已知未关闭问题/边界：telethon 协程取消失效仍可能留下悬空协程（靠承认悬空判 failed + 进程重启兜底）；用户下载 dl 并行路径用体量上限而非 120s idle 看门狗（REQ-1-1-6 已知局限）；REQ-1 验收结论以 REQ-1-1-5 收尾实测为准（详情见 `docs/tasks/REQ-1-1-5.md`）
- **🔴 BUG-2（严重·待解决，2026-12-28）**：桥接服务连接异常风暴（同 session 多路建连 → `MsgidDecreaseRetryError` 无限重试 + `WinError 64` 34.5 万次断连）把 CPython pymalloc 堆水位顶到 31.6 GB 且空 arena 不归还，整机提交内存 99.1%。已禁用 `include:dsh-tgview` 并停机止血；**修复验收前不得重启服务**。详见 `docs/issues/BUG-2.md` 与 `docs/requirements/REQ-1.md` §13。
