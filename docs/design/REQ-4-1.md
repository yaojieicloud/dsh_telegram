# REQ-4-1 媒体查看与播放 实现设计

## 1. 所属需求

- 需求编号：REQ-4（docs/requirements/REQ-4.md）

## 2. 设计目标

播得快（首字节快 + 带宽吃满）、播过即缓存、断链照播；流式路径是全库唯一正确的下载落盘范本（.part→完验→转正），REQ-1 统一执行器以它为蓝本。

## 3. 技术方案

### 3.1 /stream 三级命中链

```
请求 /stream?chat=&id=
 ① 根缓存原片(_media_existing, 兼容 telethon 自动补扩展名) ──命中──► 本地 Range 服务
 ② bulk 归档索引(_bulk_lookup, manifest+文件名兜底) ──命中──► 本地 Range 服务
 ③ streams/{cid}_{mid}.mp4 + .meta 完整 ──命中──► 本地 Range 服务
 ④ miss: Range 解析
     start=0 ──► 渐进式全量流(_stream_parallel_head) 边播边落盘
     start>0 ──► single-flight 并行填完整缓存(_fill_stream_cache, 16 路) 后 206
```

### 3.2 渐进式流（_stream_parallel_head）

- 16 路取数按 stride 交错分片（fetcher i 负责分片 i, i+16, i+32…），ahead 窗口（Semaphore 24）限内存
- 按分片序号排队写 HTTP 响应管道（events[i].wait()）——首字节和持续吞吐都吃满并行带宽
- `_Pipe`：telethon 逐块回调投给本请求专属守护线程（FIFO 队列保序）写 wfile + 同步落盘 .part——回调发生在共享 _loop 上，客户端暂停使 TCP 窗口关死时 wfile.write 会阻塞，直接写会拖死 loop 上全部 RPC
- 收尾：drain(60s) 等在途 chunk → 长度与远端 size 相符才 replace 转正 + 写 .meta；不符删 .part 不转正

### 3.3 seek 填充（_fill_stream_cache + _serve_stream_range）

- single-flight：_FILLS 按视频键登记 Event，首个 seek 触发后台线程填充，等待者共享同一份结果（wait 上限 600s）
- 填充用 _download_parallel（16 路分片偏移写预分配文件）→ 完验尺寸 → 转正 + meta
- 填充完成 _signal_stream_fill 通知所有等待者，从盘上服务 206

### 3.4 本地文件服务（_serve_file）

- 单段 Range（含 bytes=-N 尾段）解析；多段/解析失败回退 200 全量（Content-Length 永不算错）
- mime 按扩展名推，认不出回 octet-stream

### 3.5 缩略图链（/thumb /thumbimg）

th_ 缓存命中 → _bulk_thumb（bulk 图片原片直给/视频 ffmpeg 抽帧 scale=320 落 th_）→ 实时 thumb_path（photo 取最大尺寸 index，document 取 thumbs 末位；scope 外用 tmp_th_ 临时文件，请求完即删）。同目标并发下载按路径锁串行化。

### 3.6 VLC（/play）

dry 探测（不启动只回目标）；_find_vlc 三级探测（PATH→Program Files→注册表）；_raise_window_for_pid 用 AttachThreadInput 借前台线程输入权再 SetForegroundWindow（解决 Popen 父进程无前景权时新窗口被压底）。

### 3.7 查看器（client.js）

状态 {list, gi, url, kind, cid}；图片翻页时当前图拉 /media 原图（urlCache 按频道:mid 键，trim 200）+ 邻图预取；键盘 ←→/Esc；X 悬停浮现（不挡画面）；跨频道媒体带 cid（onExpandIn）。

## 4. 涉及文件

- 现状文件：server.py（/stream /thumb /thumbimg /media /file /avatar /play、_stream_parallel_head、_Pipe、_fill_stream_cache、_serve_stream_range、_serve_file、_bulk_thumb、_find_vlc、_raise_window_for_pid、_evict_streams_to_cap）；client.js（VideoCard/PhotoCard/Album cell/查看器）

## 5. 风险评估

- seek 首次等待与视频大小成正比（16 路并行下 111MB≈7s，可接受）
- _FILLS 键无 TTL 清理（会话内累积，量级小）——已知，REQ-1 统一执行器时一并处理
- 播放中客户端断开：守护线程写 wfile 抛错被吞，.part 因尺寸不符不转正（自洽）

## 6. 关联任务预估

无（已实现）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27）
