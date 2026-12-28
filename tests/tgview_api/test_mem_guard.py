# -*- coding: utf-8 -*-
"""test_mem_guard.py — 内存自保护单元+Mock（REQ-7-1-10 §4；设计 §4 不变量 8）。

断言清单：
  1) 阈值常量：MEM_COMMIT_LIMIT_GIB == 6，字节阈值 = 6×1024³
  2) commit 低于阈值：不告警、不停机、不动作
  3) commit 超阈值：可见告警（alert 钩子被调）+ halt_reason.json{reason:"memory_limit", wait_seconds:0, ts}
     + HALT.pending == 87 + 请 uvicorn 干净停；单次高内存窗口只触发一次；绝不 execv/自拉起
  4) 阈值 monkeypatch 调低后同样触发
  5) 停前进度落盘：队列状态（queue.json）与下载任务（downloads.json）已保存；再次启动执行器后 phase 保留续跑
  6) commit_bytes() 在本机可读（Windows PagefileUsage > 0）

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_mem_guard.py
"""
import importlib
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
from _roads_fake import wait_until  # noqa: E402


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("app", None)
    importlib.reload(config)
    app = importlib.import_module("app")
    yield app, tmp_path
    app.stop_mem_guard()
    app.HALT["pending"] = None
    app.ROADS.stop()
    app.EXECUTOR.close()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def test_threshold_constant_is_6_gib(app):
    app_, tmp = app
    assert config.MEM_COMMIT_LIMIT_GIB == 6
    assert config.MEM_COMMIT_LIMIT_BYTES == 6 * 1024 ** 3
    assert app_.MemGuard().limit_bytes == 6 * 1024 ** 3


def test_below_threshold_no_alert_no_halt(app):
    app_, tmp = app
    alerts, shutdowns = [], []
    app_.HALT["shutdown"] = lambda: shutdowns.append(1)
    g = app_.MemGuard(limit_bytes=1024 ** 3, interval=0.05, measure=lambda: 512 * 1024 ** 2, alert=alerts.append)
    g.start()
    time.sleep(0.4)
    g.stop()
    g.join(2)
    assert len(g.samples) >= 3 and g.triggered == 0 and alerts == [] and shutdowns == []
    assert app_.HALT["pending"] is None and not os.path.exists(os.path.join(tmp, "halt_reason.json"))


def test_above_threshold_alerts_writes_marker_sets_exit_87_and_requests_shutdown_once(app, monkeypatch):
    app_, tmp = app
    alerts, shutdowns = [], []
    app_.HALT["shutdown"] = lambda: shutdowns.append(1)
    execv_calls = []
    monkeypatch.setattr(os, "execv", lambda *a, **k: execv_calls.append(a))
    monkeypatch.setattr(os, "execve", lambda *a, **k: execv_calls.append(a))
    monkeypatch.setattr(sys, "exit", lambda *a: execv_calls.append(("exit", a)))   # 守护线程不得直接退进程
    values = iter([7 * 1024 ** 3, 7 * 1024 ** 3, 7 * 1024 ** 3, 7 * 1024 ** 3])
    g = app_.MemGuard(limit_bytes=6 * 1024 ** 3, interval=0.02, measure=lambda: next(values, 7 * 1024 ** 3),
                      alert=alerts.append)
    g.start()
    wait_until(lambda: g.triggered == 1, timeout=3, what="触发标记停")
    g.join(3)
    assert g.triggered == 1, "单次高内存窗口只触发一次"
    assert len(alerts) == 1 and "内存超过" in alerts[0] and "重新启动服务" in alerts[0]
    assert shutdowns == [1], "请 uvicorn 干净停（should_exit）"
    assert app_.HALT["pending"] == 87 and app_.HALT["reason"] == "memory_limit"
    d = json.load(open(os.path.join(tmp, "halt_reason.json"), encoding="utf-8"))
    assert d["reason"] == "memory_limit" and d["wait_seconds"] == 0 and abs(d["ts"] - time.time()) < 5
    assert execv_calls == [], "绝不 execv/自拉起/直接退进程"
    # 守护线程触发后自行退出，不再采样
    assert not g.is_alive()


def test_lowered_threshold_triggers(app, monkeypatch):
    app_, tmp = app
    monkeypatch.setattr(config, "MEM_COMMIT_LIMIT_GIB", 1)
    monkeypatch.setattr(config, "MEM_COMMIT_LIMIT_BYTES", 1 * 1024 ** 3)
    alerts = []
    app_.HALT["shutdown"] = lambda: None
    g = app_.MemGuard(interval=0.02, measure=lambda: 2 * 1024 ** 3, alert=alerts.append)   # 默认读 config
    g.start()
    wait_until(lambda: g.triggered == 1, timeout=3, what="调低阈值后触发")
    g.join(2)
    assert alerts and app_.HALT["pending"] == 87


def test_progress_flushed_before_exit_and_phase_preserved_on_restart(app):
    app_, tmp = app
    # 造一个有条目的队列 + 一个下载任务，再触发标记停
    app_.EXECUTOR.add(777, None, "频道M")
    app_.EXECUTOR.journal.set_phase("777_main", "drain")
    app_.TASKS["777_1"] = {"id": "777_1", "chat": 777, "mid": 1, "name": "777_1.mp4", "out": "", "status": "done",
                           "progress": 1, "done": 1, "total": 1, "path": "", "size": 1, "message": "",
                           "created": time.time()}
    alerts = []
    app_.HALT["shutdown"] = lambda: None
    assert app_.MemGuard(limit_bytes=10, interval=0.01, measure=lambda: 100, alert=alerts.append).check_once() is True
    q = json.load(open(os.path.join(tmp, "queue.json"), encoding="utf-8"))
    assert q["items"][0]["phase"] == "drain", "队列 phase 已落盘"
    assert json.load(open(os.path.join(tmp, "downloads.json"), encoding="utf-8"))[0]["id"] == "777_1"
    # 再次启动（新执行器实例读同一状态文件）：phase 保留，不重扫
    from executor import QueueExecutor
    ex2 = QueueExecutor(loop=app_.ROADS.aux_loop or __import__("asyncio").new_event_loop(),
                        journal_path=os.path.join(tmp, "queue.json"), mirror_dir=os.path.join(tmp, "mirror"),
                        bulk_root=os.path.join(tmp, "bulk"), client_factory=lambda: None,
                        peer_factory=lambda cid: cid, pager=lambda *a: None)
    try:
        it = [i for i in ex2.journal.snapshot()["items"] if i["id"] == "777_main"][0]
        assert it["phase"] == "drain" and it["status"] in ("pending", "running"), "重新启动后从断点续跑、不重扫"
    finally:
        ex2.close()


def test_commit_bytes_readable_on_this_host():
    sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))
    import importlib as _il
    _il.reload(config)
    import app as _app
    try:
        v = _app.commit_bytes()
    except Exception:
        v = 0
    assert v > 0, "本机应能读到进程 commit（Windows PagefileUsage）"
    assert _app.memory_alert_text(6 * 1024 ** 3).startswith("tgview 服务内存超过 6.0 GiB")
