# REQ-5-1 下载 实现设计

## 1. 所属需求

- 需求编号：REQ-5（docs/requirements/REQ-5.md）

## 2. 设计目标

用户点了就下（无人肉节奏）；大文件快（16 路分片）；下完的一定是好的（完验）；任务可追溯可恢复。

## 3. 技术方案

### 3.1 任务流水线

```
POST /download {chat,id,out,topic}
  ├─ 同键短路: done+文件在+完验通过 → 直接返回; 残件标 done → 删文件重下
  ├─ queued/downloading → 直接返回现任务
  └─ 入队: _fetch_msg 抓元信息(时长/宽高/标题/子分组镜像反查) → TASKS[id] 落盘 → 全局 _q
5×worker（各自独立事件循环 + 独立 telethon client）
  认领 → status=downloading → _download_parallel(16 路) → 完验 → done/删文件 error
```

- 任务 id = `{chat}_{mid}`；worker 队列混型归一（字符串=下载任务 id，dict=预抓任务）——历史上字符串形态在 t.get 上炸过整个 worker，已修
- worker 自监督：session 读取/connect 失败/断线 → 重建自己的 client，重建失败睡 5s 重来；线程级兜底（_worker_main 整体崩也 5s 重启）

### 3.2 并行分片下载（_download_parallel）

- Document 大文件：N 路 _iter_download 按 stride 取分片（offset=i*part_size, stride=part_size*nparts），偏移写同一预分配文件（truncate(size)），写锁保序
- 非 Document / <2 分片：回退 download_media
- 进度回调聚合 written 计数 → task.progress
- 失败：关句柄删目标文件再抛（不留半截）

### 3.3 完验与安全

- `_verify_media`：ffprobe -show_entries stream=codec_type，rc!=0/无流/超时(25s) = 坏；无 ffprobe 时放行（不误杀）；图片只查非零字节
- 文件名消毒：document 自带文件名剥目录段（`_safe_name`），join 后 realpath 前缀边界校验（`_safe_target`，兄弟目录同前缀不能过）——防 `..\evil` 与绝对路径逃逸
- 下载目录固定 C:\Users\Yaojie\Downloads 域（DL_DIR_SAFE 参与 /file 白名单）

### 3.4 持久化与恢复

- downloads.json：TMP+replace 原子写，保最近 500 条（_TASKS_KEEP）；TASKS 读写持 RLock
- _load_tasks（启动时）：downloading→error「重启中断」；queued→重新 _q.put
- 删除：文件移 CACHE/trash/（重名加时间戳前缀），任务记录移除

### 3.5 客户端（client.js DlRow + 下载面板）

- 面板为页签式（BUG-1 修复口径）：「下载任务」「缓存视频」两页签互斥，全面板唯一 `.tgv-dllist` 滚动区；下载页签挂状态过滤/保存目录/最近目录，缓存页签挂搜索/缓存统计
- 缩略图（/thumbimg）+ 状态胶囊（排队/下载中%/完成/失败，语义色固定不吃主题）+ 来源行（频道›小组·#mid·时长）+ 进度条
- 定位 jumpToPost：切频道/话题 → 目标比首屏旧先 ensureCoversTo 补拉 → anchorJump 锚定（250/800/2000ms 纠正）
- 下载目录行 + 最近目录 chips（localStorage recentDirs 上限 6）

## 4. 涉及文件

- 现状文件：server.py（/download /downloads /downloads/delete、_worker_main、_download_parallel、_fetch_msg、_dl_meta_of、_dl_topic_of、_safe_name/_safe_target、_verify_media、_save_tasks/_load_tasks）；client.js（DlRow、下载面板、jumpToPost/anchorJump、onDownload 族）

## 5. 风险评估

- worker 的 get_messages/_download_parallel 无超时上限（依赖传输层）——结构性缺陷，REQ-1 统一执行器收编时加有界等待
- 单任务无断点续传：中断整重下（大视频代价高，已知取舍）

## 6. 关联任务预估

无（已实现；路径收编归 REQ-1）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27）
