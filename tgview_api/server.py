"""tgview_api.server — 薄入口（REQ-7-1-7）：单实例探测 → 起三路连接 + 缓存队列 → uvicorn(app)。

业务与端点全部在 app.py；本文件只负责进程生命周期：
  - 单实例互斥：先独占探测端口，已有人监听直接退出（2026-12-26 事故：多实例共用会话互相搞挂触发 429）
  - 绑定成功（= 唯一监听者）才建连 + 起调度：看门狗在重启缝隙里抢启的实例会探测失败退出
  - 退出码：86 = 429 限流干净停，87 = 内存超限干净停（halt_reason.json 由 roads/app 触发，见 K8/K10）
"""
import os
import socket
import sys

# 看门狗拉起的进程 stdout 是 gbk：频道名带 emoji 会炸 print
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import uvicorn
from config import PORT, HOST, CACHE_REAL
import app as _app


def _port_free(host, port):
    """探测 socket 不设 SO_REUSEADDR：Windows 上端口被占才会真正报 EADDRINUSE。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def main():
    if not _port_free(HOST, PORT):
        print(f"[tgview] another instance already listening on {HOST}:{PORT}, exiting", flush=True)
        sys.exit(1)
    _app.clear_halt_reason()           # 新进程启动即消费旧标记，防陈旧 halt_reason 误触发看门狗分支
    _app.setup_logging()               # Python 自管轮转日志（server.log 50MB×3 备份）
    _app._pf_load_state()
    _app.ROADS.start()                 # 3 具名槽启动各建一次、终身持有（工厂唯一造连）
    _app.EXECUTOR.start_dispatch()
    # uvicorn Server 对象：标记停（429/内存）时由 app.HALT 钩子置 should_exit → 干净停 → 按退出码退出
    server = uvicorn.Server(uvicorn.Config(_app.app, host=HOST, port=PORT, log_level="warning", access_log=False))
    _app.HALT["shutdown"] = lambda: setattr(server, "should_exit", True)
    _app.write_pid()                   # server.pid 纯整数 PID（看门狗验身用）
    _app.start_mem_guard()             # 内存自保护：commit > 阈值 → 告警 + 标记停 exit 87（不自动重启）
    print("tgview_api listening on %s:%d pid=%d cache=%s" % (HOST, PORT, os.getpid(), CACHE_REAL), flush=True)
    code = 0
    try:
        server.run()
    finally:
        code = int(_app.HALT["pending"] or 0)   # 86 = 429 标记停，87 = 内存标记停，0 = 正常/宿主停止
        _app.stop_mem_guard()
        _app.EXECUTOR.close()
        _app.ROADS.stop()
        _app.remove_pid()
    if code:
        print("[tgview] exiting with code %d (%s)" % (code, _app.HALT["reason"]), flush=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
