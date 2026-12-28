# README.md — dsh_telegram 项目总入口

## 1. 项目简介

**@local/dsh-tgview**：DeepSeek Harness（DSH）侧栏里的 Telegram 只读复刻面板。三栏视图（分组 / 会话列表 / 消息流），纯浏览 + 媒体查看 + 下载 + 本地缓存，不含发送/回复/编辑/转发。

三个组成部分：

| 部分 | 文件 | 职责 |
|---|---|---|
| Host 半区 | `index.js` | 探测/拉起/看门狗守护 Python 桥接服务（127.0.0.1:35999） |
| Client 半区 | `client.js` | 三栏 UI（单文件 React，无构建），直连桥接 |
| 桥接服务 | `tgview_api/server.py` | HTTP JSON API + MTProto（telethon/opentele2）+ 缓存执行核心 |

## 2. 技术栈

- **Host/Client**：Node.js（DSH 宿主插件 API：`window.__ModuleLoader__` / `ctx.slots`），React（宿主 require，零 npm 依赖，无构建）
- **桥接**：Python 3.13（anaconda3）+ telethon + opentele2（TelegramDesktop API 伪装）
- **外部工具**：ffmpeg/ffprobe（缩略图抽帧 + 完整性校验）、VLC（外部播放）
- **登录态**：复用 tg-download 技能的 session.txt，不独立登录

## 3. 项目结构

目录树与职责详见 `docs/init/project-structure.md`。
运行时数据全部在 `D:\dsh-tgview-cache`（81+ GB，不进 git），布局详见 `docs/init/architecture.md` §7。

## 4. 依赖说明

依赖清单详见 `docs/init/dependencies.md`。

## 5. 架构设计

架构模式、核心模块、数据流、接口契约、状态管理详见 `docs/init/architecture.md`。
缓存执行核心已由 REQ-1 重造并切换：独立模块 `tgview_api/executor.py` 提供三层机制——`Journal`（queue.json v2 `phase` 状态机 scan/scan_done/drain/topics/done + `progress.run` 轮内计数与持久水位分家）、`Supervisor`（每条目 `_ItemSupervisor` 监督线程，不经 asyncio loop 的线程级死表默认 300s 判停滞，收尸三段式后判 failed 放行队列）、`download_media_unified`（统一执行器直接覆盖队列排水与预抓 pfimg/pfvid；用户下载 dl 保留 `_download_parallel` 并行分片内核并统一体量上限与 `_verify_media` 完验）。历史缺陷与重构需求见 `docs/requirements/REQ-1.md`；当前处于验收实测收尾阶段（**子分组相实测进行中**，见 `docs/tasks/REQ-1-1-5.md`）。

## 6. 需求总览

功能模块与边界约束详见 `docs/overview.md`。当前状态：REQ-1（缓存功能执行核心重构）新核心已落地切换并进入真频道验收收尾（子分组相实测进行中）；REQ-2 ~ REQ-6 为已实现逆向归档（REQ-6/REQ-6-1 已同步新核心现状）。

## 7. 开发规范

- 流程入口：it-workflow 技能（`/需求` `/设计` `/任务` `/问题` 等指令体系），文档体系在 `docs/`
- 级联同步纪律：需求验收通过后，已有文档必须同步更新（见 `docs/requirements/INDEX.md`）

## 8. 注意事项（坑点）

- **单实例互斥**：server.py 启动先独占探测 35999 端口，已在跑就退出；曾发生三实例共用会话互踢触发 429 的事故，勿绕过（且只有绑定成功的唯一监听实例才 `EXECUTOR.start_dispatch()` 起队列调度，防双跑）
- **缓存目录写死**：`D:\dsh-tgview-cache`（TGVIEW_CACHE 仅作显式覆盖）——三种拉起方式曾各落不同 cache 导致数据"丢失"，2026-12-27 决策写死
- **执行核心残余约束（旧结构性缺陷已修）**：旧调度/walk/`_q_lane` 无声冻结、状态空洞、计数跨轮混入、lane 90s 一刀切超时已由新核心机制性消除；仍需注意：telethon 协程取消失效可能留下悬空协程（监督者承认悬空判 failed 放行 + 进程重启兜底），用户下载 dl 并行路径靠体量上限而非 120s idle 看门狗兜底；**子分组（topics）相验收实测进行中**（曾暴露非论坛频道 topics 防护边界，详见 `docs/tasks/REQ-1-1-5.md`）
- **提交前核对工作区**：P0 基线与 REQ-1 主体切换已分批提交，但实测期修复批次可能存在未提交改动；提交前先 `git status` 核对并遵守仓库整洁纪律（无临时脚本/备份文件入库）
- 面向 Telegram 的 RPC 全部走人肉节奏（随机间隔 + FloodWait 退让），勿改成激进并发
