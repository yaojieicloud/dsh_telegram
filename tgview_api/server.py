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
    _app._pf_load_state()
    _app.ROADS.start()                 # 3 具名槽启动各建一次、终身持有（工厂唯一造连）
    _app.EXECUTOR.start_dispatch()
    print("tgview_api listening on %s:%d pid=%d cache=%s" % (HOST, PORT, os.getpid(), CACHE_REAL), flush=True)
    try:
        uvicorn.run(_app.app, host=HOST, port=PORT, log_level="warning", access_log=False)
    finally:
        _app.EXECUTOR.close()
        _app.ROADS.stop()


if __name__ == "__main__":
    main()
