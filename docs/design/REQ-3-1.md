# REQ-3-1 消息流 实现设计

## 1. 所属需求

- 需求编号：REQ-3（docs/requirements/REQ-3.md）

## 2. 设计目标

读消息的体感对齐官方客户端：秒开（镜像）、无限上滚不跳视口、切回原地、已读不吵服务器；话题/线程/链接展开共用主渲染路径。

## 3. 技术方案

### 3.1 拉取与镜像合并

- `/messages` 参数：`id/limit/before_id/after_id/dir=old/quotes=0/topic`；默认最新一页（旧→新排序返回）
- 25s 封顶；`quotes=0` 整批跳引用抓取（引用是逐消息 RPC，全量历史时是最大延迟源；引用抓取限并发 8、单条 5s 超时）
- `_merge_rows`：镜像合并按 id 去重，旧记录的 quote 保底不丢；每 mkey（all/topic_id）镜像封顶 3000 条
- 哨兵协议：`(False, None)`=瞬时故障→客户端 3s 自动重试；`None`=话题真空→空态
- 话题「最旧优先」：GetReplies 只支持向后翻页，首开反向遍历全量（封顶 100 页×100 条）落镜像并记 full_topics 标记，之后各页直接走镜像

### 3.2 滚动与已读（client.js 核心难点）

- **无限上滚**：顶部哨兵 div + IntersectionObserver（rootMargin 600px 预取，滚轮顶到边界不发 scroll 事件也能触发）+ scrollTop<900 双保险
- **视口不跳**：prepend 前记锚点消息 id，DOM 提交后按 id 现查节点、用 getBoundingClientRect 差值补偿（不用 scrollHeight 差——masonry+懒加载下不可靠）；250/800/2000ms 三次渐进纠正
- **手动滚动让路**：wheel/touchmove/翻页键置 manualScrollRef，补偿窗口内不再拽回——不跟用户抢滚动条
- **位置恢复**：savedPos（滚动位置持久化，去抖 800ms）优先 → 已读水位节点锚定 → 落底；恢复完成前不保存位置（防首屏渲染的脏 0 钉死下次恢复）
- **已读水位**：IntersectionObserver threshold 0.15，滚进视口 markRead（localStorage v2，内存 trim 200 键，写盘去抖 800ms）；跳转中（jumpingRef）路过不标
- **过期回调丢弃**：activeKeyRef/msgsKeyRef 双引用，切会话后的旧异步回调一律丢弃

### 3.3 线程与链接展开

- `/thread`：replies.replies 判计数 → linked channel（GetFullChannelRequest 兜底）→ 线程根（最新评论的 reply_to 反查，GetDiscussionMessageRequest 兜底）→ GetReplies 取 id 列表（返回消息残缺）→ get_messages 逐条拉全量；镜像 threads 上限 50 线程/频道
- `/linkpost`：t.me/c/{id}/{mid} 与 t.me/{username}/{mid} 两路解析；相册帖前后 ±15 条窗口找同 grouped_id 兄弟；_LP_MEM 10 分钟 TTL（防滚动重渲染重复打 RPC），写入时顺手清过期项

### 3.4 渲染

- buildItems：按 grouped_id + 连续性切「单条/相册」两种渲染单元；相册 column-count 瀑布流（≥6 张 3 列），图预留 aspectRatio
- content-visibility: auto + contain-intrinsic-size（长列表只渲染可视区）

## 4. 涉及文件

- 现状文件：client.js（loadMsgs/loadOlder/ensureCoversTo/滚动恢复与补偿/已读 IO/Album/LinkPost/线程视图）；server.py（/messages /topics /thread /linkpost、_fetch、_topic_oldest_first、_merge_rows）

## 5. 风险评估

- ensureCoversTo 最多补拉 6 页（600 条），更旧的定位目标靠「目标不在已加载范围」提示兜底
- 已读水位换设备不迁移（设计如此：不同步服务器）

## 6. 关联任务预估

无（已实现）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27）
