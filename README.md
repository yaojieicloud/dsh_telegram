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
已知结构性缺陷与重构需求见 `docs/requirements/REQ-1.md`（缓存执行核心重构，进行中）。

## 6. 需求总览

功能模块与边界约束详见 `docs/overview.md`。当前状态：REQ-1（缓存功能执行核心重构）需求梳理中。

## 7. 开发规范

- 流程入口：it-workflow 技能（`/需求` `/设计` `/任务` `/问题` 等指令体系），文档体系在 `docs/`
- 级联同步纪律：需求验收通过后，已有文档必须同步更新（见 `docs/requirements/INDEX.md`）

## 8. 注意事项（坑点）

- **单实例互斥**：server.py 启动先独占探测 35999 端口，已在跑就退出；曾发生三实例共用会话互踢触发 429 的事故，勿绕过
- **缓存目录写死**：`D:\dsh-tgview-cache`（TGVIEW_CACHE 仅作显式覆盖）——三种拉起方式曾各落不同 cache 导致数据"丢失"，2026-12-27 决策写死
- **已知待修问题**：缓存执行核心存在结构性缺陷（无声冻结、状态空洞、四路下载标准不一），REQ-1 重构进行中，详情与雷区见 REQ-1.md §2
- **工作区有大量未提交代码**（~3750 行，含缓存队列全体系），提交前先过 P0 任务
- 面向 Telegram 的 RPC 全部走人肉节奏（随机间隔 + FloodWait 退让），勿改成激进并发
