# 项目结构

## 目录树

```
dsh_telegram/                        # 仓库根（DSH 插件包 @local/dsh-tgview）
├── README.md                        # 项目总入口（本文件体系导航）
├── index.js                         # Host 半区：桥接服务守护（97 行）
├── client.js                        # Client 半区：三栏 UI，单文件 React 无构建（3051 行）
├── package.json                     # 插件清单：exports / DSH bundle 声明 / icon
├── cordis.patch.yml                 # bundle 补丁：插件注册 + 运行配置（端口/路径/缓存目录）
├── icon.svg                         # 侧栏图标
├── docs/                            # it-workflow 文档体系
│   ├── overview.md                  # 需求总览
│   ├── PROGRESS.md                  # 进度（多任务并行恢复）
│   ├── init/                        # 初始化文档（本目录）
│   │   ├── project-structure.md     # 项目结构（本文件）
│   │   ├── dependencies.md          # 依赖清单
│   │   └── architecture.md          # 架构设计（代码逆向梳理）
│   ├── requirements/                # 需求梳理分析
│   │   ├── INDEX.md
│   │   └── REQ-1.md                 # 缓存功能执行核心重构
│   ├── design/                      # 方案设计（空，待 /设计）
│   ├── tasks/                       # 任务拆解（空，待 /设计）
│   ├── issues/                      # 问题单（空）
│   ├── ui/                          # UI 设计稿（先于 it-workflow 存在）
│   │   ├── interaction-spec.md      # UI 交互稿 v1
│   │   └── ui-prototype.html        # 可点原型
│   └── p3-design-proposal.md        # P3 追剧功能设计稿（待拍板，未立项）
└── tgview_api/                      # Python 桥接服务
    ├── server.py                    # HTTP API + MTProto + 缓存执行核心（4298 行）
    ├── gentle_cache.py              # 人肉节奏补抓 worker（独立子进程，360 行）
    └── verify_videos.py             # 存量视频完整性校验+清理（124 行）
```

## 各目录职责

- **仓库根**：只放插件入口与清单类文件（index.js / client.js / package.json / cordis.patch.yml / icon.svg / README.md）——package.json 的 exports 指向根目录这些路径，是 DSH 插件加载契约，**不能移动**
- **tgview_api/**：Python 侧全部正式代码
- **docs/**：it-workflow 文档体系 + 既有设计稿（ui/、p3-design-proposal.md 为历史文档，编号体系外的存量）

## 运行时数据（不进 git，.gitignore 已挡）

```
D:\dsh-tgview-cache/                 # 缓存根（TGVIEW_CACHE 可覆盖，默认写死）
├── bulk/                            # 批量归档：{频道名}/{topic}/ 下的媒体 + manifest.json + posts.md
├── mirror/                          # 频道镜像 JSON：dialogs/topics/msgs/threads（0.json=会话列表）
├── streams/                         # 流缓存 {cid}_{mid}.mp4 + .meta + .part
├── avatars/                         # 频道头像
├── trash/                           # 回收站（删除不硬删）
├── queue.json                       # 缓存队列状态（水位/游标/条目）
├── prefetch-state.json              # 预抓水位（含 vid_ 前缀视频线）
├── downloads.json                   # 下载任务记录
├── scope.json / banned.json         # 缓存范围 / 封禁频道闸门
├── worker-log.txt / server-auto.log # 运行日志
└── verify-report.json / gentle-status.json / dbg.log
```

## 约定

- 测试目录 `tests/` 尚未建立：现有代码无测试，REQ-1 的 P1 阶段将首次引入（假客户端单测）
- `tgview_api/__pycache__/` 已被 .gitignore 覆盖，勿提交
