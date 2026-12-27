# REQ-2-1 会话浏览 实现设计

## 1. 所属需求

- 需求编号：REQ-2（docs/requirements/REQ-2.md）

## 2. 设计目标

列表数据「镜像秒回 + 后台短超时刷新」，实时链路挂死时面板不卡；封禁频道零 RPC；客户端零依赖快照秒开。

## 3. 技术方案

### 3.1 数据流

```
client.js                          server.py                    Telegram
───────                            ─────────                    ────────
GET /dialogs ────────────────────► 镜像 0.json 命中?
  │                                 ├─ 命中: 秒回 + 起后台线程(8s 超时刷新镜像)
  │                                 └─ 未命中: 实时拉(4s 超时)→写镜像→回
GET /filters ─────────────────────► GetDialogFiltersRequest(30s 缓存)
localStorage 快照(DLG/FOLD_CACHE)  面板打开即渲染(镜像/快照二选一秒显)
```

### 3.2 关键实现

- **dialog_row**：id/title/kind/unread/pinned/color/link/preview/time 一行化；头像色 `hsl(md5(id)%360, 55%, 45%)`（资料图加载失败回退色块首字）
- **未读清零**：openChat 本地置 0（不调 markRead RPC，手机端不受影响）
- **封禁注入**：/dialogs 回包前按 banned.json 给行打 `banned` 标记（utf-8-sig 容忍 BOM 手工编辑）
- **客户端缓存键**：`tgv_dialogs_v1` / `tgv_folders_v1`（localStorage）；自动刷新间隔 3 分钟；手动刷新走 `fresh=1` 绕过镜像
- **信息抽屉**：/channel（GetFullChannelRequest：成员数/简介）+ /avatar（av查avatars/{pid}.jpg，miss 才 get_profile_photos 拉一张，同目标并发下载串行化）
- **缓存足迹徽章**：10s 轮询 POST /bulkstats（前 80 个可见会话标题 → 文件数/字节/manifest 帖数）

### 3.3 接口契约

`GET /filters`（分组：id/title/include/exclude）、`GET /dialogs?limit=&folder=&fresh=`、`GET /channel?id=`、`GET /avatar?id=`（JPEG 字节流/404）、`POST /bulkstats {titles}`。错误回 JSON 500，永不连接重置。

## 4. 涉及文件

- 修改：无（逆向归档，现状即设计）
- 现状文件：client.js（rail/chats 渲染、Ava、drawer、loadLists/refreshLists）；server.py（do_GET /filters /dialogs /channel /avatar、dialog_row、avatar_color、_bg_dialogs）

## 5. 风险评估

- 分组数据是服务器侧真值，本地不缓存 include/exclude 变化 → 依赖 3 分钟刷新节奏（可接受）
- 头像文件名不含内容哈希，频道换头像后旧图不失效（低优先级已知项）

## 6. 关联任务预估

无（已实现；缺陷改造归 REQ-1/后续需求）

## 7. 状态

- 设计状态：✅已确认（逆向归档 2026-12-27）
