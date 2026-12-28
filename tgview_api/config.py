"""tgview_api.config — 全服务常量单源（REQ-7-1 §3.8 符号与配置冻结表）。

冻结表内的常量名与默认值不得随意改动（改动需走变更流程）。
其余为项目级基础常量（端口 / 路径 / 退出码），同样只在这里定义，
server.py / app.py / roads.py 一律 `from config import ...` 读取，不再散落。
"""
import os

# ---- §3.8 冻结表（常量名 + 默认值照抄；单位见表） ----
VIDEO_PARTS = 4                     # 视频单文件下载分片并发数
BROWSE_INFLIGHT = 1                 # 浏览路在途请求上限（严格排队）
STALE_CHECK_TIMEOUT_S = 15          # 浏览查新超时（秒）
RECONNECT_BACKOFF = (5, 10, 30, 60)  # 路重连退避序列（秒，末项封顶）；429 未给等待时间时 T 的退避取值
MEM_COMMIT_LIMIT_GIB = 6            # 内存 commit 阈值，单位 GiB（1 GiB = 1024**3 字节），可调低
WATCHDOG_MAX_RESTARTS = 3           # 无标记崩溃在窗口内最多自动拉起次数（第 4 次死不拉）
WATCHDOG_WINDOW_MIN = 30            # 看门狗统计窗口（分钟）
WATCHDOG_429_MAX_CONSECUTIVE = 10   # 单路连续 429 触发整服务标记停的阈值
LOG_MAX_MB = 50                     # 单日志文件大小上限（MB，按 50*1024**2 字节）
LOG_BACKUP_COUNT = 3                # RotatingFileHandler 备份份数（活动文件 + 3 个备份）
PIPE_QUEUE_CHUNKS = 64              # _Pipe 有界队列块数上限（约 16 MiB/路）
FILLS_CAP = 512                     # _FILLS 容器条目上限
DL_LOCKS_CAP = 256                  # _DL_LOCKS 容器条目上限
SKIP_CAP = 1024                     # _SKIP 容器条目上限
STREAM_MAX_CONCURRENCY = 2          # 在线同时播放并发流上限（每路管道约 16 MiB，合计 ≤32 MiB）
WATCHDOG_429_RETRY_MARGIN_S = 5     # 看门狗 429 标记停后自动拉起前的额外余量秒数

# ---- 派生值（不单独冻结，由上表推出） ----
MEM_COMMIT_LIMIT_BYTES = MEM_COMMIT_LIMIT_GIB * 1024 ** 3
LOG_MAX_BYTES = LOG_MAX_MB * 1024 ** 2

# ---- 项目基础常量（集中存放） ----
# 端口默认 35999；E2E/soak 用临时端口（TGVIEW_PORT 覆盖，不影响冻结表）
PORT = int(os.environ.get("TGVIEW_PORT") or 35999)
HOST = "127.0.0.1"
HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_SESSION = r"C:\Users\Yaojie\.dsh\skills\tg-download\session.txt"
# 缓存根目录：env TGVIEW_CACHE 优先（宿主注入 / 测试隔离），默认写死 D 盘绝对路径
# （2026-12-27 阿垚决策：不再跟随 HERE 回退，避免多种拉起方式落到不同 cache 目录）
DEFAULT_CACHE = r"D:\dsh-tgview-cache"
CACHE = os.path.abspath(os.environ.get("TGVIEW_CACHE") or DEFAULT_CACHE)
CACHE_REAL = os.path.realpath(CACHE)

# 运行时标记文件（均在缓存目录；schema 见设计 §3.3）
PID_FILE = os.path.join(CACHE, "server.pid")                 # 纯整数 PID
HALT_REASON_JSON = os.path.join(CACHE, "halt_reason.json")    # {reason, wait_seconds, ts}
WATCHDOG_STATE_JSON = os.path.join(CACHE, "watchdog-state.json")  # index.js 写：{"state": "ok"|"halted"}

# 标记退出码（冻结）
EXIT_RATE_LIMIT_429 = 86
EXIT_MEMORY_LIMIT = 87

# 日志：Python 自管 RotatingFileHandler 落在缓存目录
LOG_DIR = CACHE
LOG_FILE = os.path.join(LOG_DIR, "server.log")

# 内存自监控采样间隔（秒）
MEM_CHECK_INTERVAL_S = 10
