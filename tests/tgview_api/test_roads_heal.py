# -*- coding: utf-8 -*-
"""test_roads_heal.py — 路自愈 / 插队 / 互守单测（REQ-7-1-2 §4；设计 §4 不变量 2、6、9、12）。

断言清单：
  1) 路连接死 → 槽内换人退避重连 5→10→30→60s 封顶；期间状态 waiting_conn；修好后队列续跑
  2) 运行中掉线（is_connected=False）→ 下一任务前验连失败 → 换人；旧 client 已断开
  3) 路线程崩 → 监督重启（槽内换人），排队任务续跑；看门线程死 → 路线程拉起（互守）
  4) 浏览路在途=1：并发请求严格 FIFO 串行
  5) 视频路队首插队 = 硬砍：在跑后台任务被 cancel、on_cancel 清残件、future 抛 RoadPreempted、插队任务先完成
  6) 任务超时 → TimeoutError 且路继续服务下一任务

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_roads_heal.py
"""
import asyncio
import logging
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
import roads  # noqa: E402
from roads import Road, RoadManager, RoadPreempted, RoadUnavailable  # noqa: E402
from _roads_fake import make_connect, wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)


class _RecordingRoad(Road):
    """记录状态迁移与退避时长（sleep 注入）。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.backoffs = []
        self.history = []

        async def _sleep(s):
            self.backoffs.append(s)
            await asyncio.sleep(0)

        self._sleep = _sleep

    def _set(self, st):
        self.history.append(st)
        super()._set(st)


def _ok(v="ok"):
    async def job(c):
        return v
    return job


# ---------- 1. 退避曲线 ----------

def test_reconnect_backoff_curve_5_10_30_60_capped_and_waiting_conn_visible():
    connect, built = make_connect(fail_times=5)
    f = roads.ConnectionFactory(connect_fn=connect)
    connect.state["factory"] = f
    road = _RecordingRoad("imgtxt", f)
    road.start()
    try:
        fut = road.submit(_ok(), bg=False)
        assert fut.result(timeout=10) == "ok"
        assert road.backoffs[:5] == [5, 10, 30, 60, 60], "退避 5→10→30→60s 封顶"
        assert "waiting_conn" in road.history
        assert len(built) == 1 and road.reconnects == 0, "启动期重试不计入重连统计"
        assert road.state == "idle"
    finally:
        road.stop()


def test_disconnected_mid_run_is_replaced_before_next_job_and_queue_resumes():
    connect, built = make_connect()
    f = roads.ConnectionFactory(connect_fn=connect)
    connect.state["factory"] = f

    async def drop(c):
        c.connected = False          # 模拟 sender 掉线
        raise ConnectionError("connection closed")

    m = RoadManager(factory=f)
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="建连")
        old = f.get_client("browse")
        q = [m.submit("browse", drop, bg=False)] + [m.submit("browse", _ok(i), bg=False) for i in range(3)]
        with pytest.raises(ConnectionError):
            q[0].result(timeout=5)
        assert [x.result(timeout=10) for x in q[1:]] == [0, 1, 2], "换人后队列续跑"
        assert f.get_client("browse") is not old and old.disconns == 1
        assert len(built) == 4 and f.live_count() == 3
    finally:
        m.stop()


def test_no_connection_road_reports_waiting_conn_then_unavailable_is_not_used(monkeypatch):
    # 重连一直失败：状态停在 waiting_conn，任务在队列里等（不丢、不误报成功）
    connect, built = make_connect(fail_times=99)
    f = roads.ConnectionFactory(connect_fn=connect)
    road = Road("video", f, backoff=(0.01, 0.01, 0.01, 0.01))
    road.start()
    try:
        fut = road.submit(_ok(), bg=False)
        time.sleep(0.3)
        assert not fut.done()
        assert road.state == "waiting_conn"
        assert road.qsize() == 1
    finally:
        road.stop()


# ---------- 3. 路崩监督重启 / 互守 ----------

def test_road_thread_crash_supervisor_restarts_and_queue_continues():
    connect, built = make_connect()
    f = roads.ConnectionFactory(connect_fn=connect)
    connect.state["factory"] = f
    m = RoadManager(factory=f)
    m.roads["imgtxt"].WATCH_TICK = 0.1
    RoadManager.WATCH_TICK_S = 0.1
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="建连")

        async def crash(c):
            asyncio.get_running_loop().stop()   # 路线程整体退出（线程级崩溃）

        bad = m.submit("imgtxt", crash, bg=False)
        after = m.submit("imgtxt", _ok("after-crash"), bg=False)
        # 监督重启的证据：重启计数 + 排队任务续跑（看门 0.1s 即拉起，不去赌"观察到死亡"的窗口）
        wait_until(lambda: m.roads["imgtxt"].restarts >= 1, timeout=10, what="监督重启路线程")
        assert after.result(timeout=10) == "after-crash"
        wait_until(lambda: m.roads["imgtxt"].alive, timeout=10, what="路线程存活")
        assert f.live_count() == 3, "重启后槽内换人，活连接仍为 3"
        assert f.built == 4
        old_img = [c for c in built if c.tag.startswith("imgtxt-")]
        assert len(old_img) == 2
        assert old_img[0].disconns == 1 and old_img[0].connected is False, "死 loop 上的旧连接须被关闭"
        assert f.get_client("imgtxt") is old_img[1]
    finally:
        RoadManager.WATCH_TICK_S = 2.0
        m.stop()


def test_watchdog_thread_death_is_restarted_by_road_threads():
    connect, built = make_connect()
    f = roads.ConnectionFactory(connect_fn=connect)
    m = RoadManager(factory=f)
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="建连")
        w1 = m._watch
        assert w1 is not None and w1.is_alive()
        # 模拟看门线程死：换成僵尸标识后由路线程下一轮拉起
        class _Dead:
            def is_alive(self):
                return False
        m._watch = _Dead()
        m.call_sync("browse", _ok(), timeout=5)
        wait_until(lambda: m._watch is not None and m._watch.is_alive() and not isinstance(m._watch, _Dead),
                   timeout=5, what="互守拉起看门线程")
    finally:
        m.stop()


# ---------- 4. 浏览在途 = 1 ----------

def test_browse_inflight_one_concurrent_requests_run_fifo():
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        events = []
        inflight = {"n": 0, "max": 0}

        def job(i):
            async def _j(c):
                inflight["n"] += 1
                inflight["max"] = max(inflight["max"], inflight["n"])
                events.append(("start", i))
                await asyncio.sleep(0.15)
                events.append(("end", i))
                inflight["n"] -= 1
                return i
            return _j

        futs = [m.submit("browse", job(i), bg=False) for i in range(4)]
        assert [x.result(timeout=10) for x in futs] == [0, 1, 2, 3]
        assert inflight["max"] == 1, "在途必须为 1"
        assert [e[0] for e in events[:2]] == ["start", "end"], "严格串行：start0 → end0 → start1 …"
        assert [e[1] for e in events if e[0] == "start"] == [0, 1, 2, 3]
        assert config_BROWSE_INFLIGHT() == 1
    finally:
        m.stop()


def config_BROWSE_INFLIGHT():
    import config
    return config.BROWSE_INFLIGHT


# ---------- 5. 插队硬砍 ----------

def test_front_insert_hard_cuts_running_background_job_and_runs_first():
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        cleaned = []
        started = []

        async def bg(c):
            started.append("bg")
            await asyncio.sleep(30)
            return "bg-done"

        async def manual(c):
            started.append("manual")
            return "manual-done"

        bg_fut = m.submit("video", bg, bg=True, on_cancel=lambda: cleaned.append("part"))
        wait_until(lambda: "bg" in started, timeout=5, what="后台任务开跑")
        manual_fut = m.submit("video", manual, bg=False, front=True)
        assert manual_fut.result(timeout=5) == "manual-done"
        with pytest.raises(RoadPreempted):
            bg_fut.result(timeout=5)
        assert cleaned == ["part"], "硬砍须触发 on_cancel 清未完成 .part"
        assert started == ["bg", "manual"]
    finally:
        m.stop()


def test_front_insert_does_not_cut_running_manual_job():
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        order = []

        async def m1(c):
            order.append("m1")
            await asyncio.sleep(0.4)
            return "m1"

        async def m2(c):
            order.append("m2")
            return "m2"

        f1 = m.submit("video", m1, bg=False)
        wait_until(lambda: "m1" in order, timeout=5, what="手动任务开跑")
        f2 = m.submit("video", m2, bg=False, front=True)
        assert f1.result(timeout=5) == "m1", "手动任务不被插队砍"
        assert f2.result(timeout=5) == "m2"
        assert order == ["m1", "m2"]
    finally:
        m.stop()


# ---------- 6. 超时不卡队列 ----------

def test_job_returning_non_coroutine_or_raising_sync_does_not_kill_road():
    connect, built = make_connect()
    f = roads.ConnectionFactory(connect_fn=connect)
    m = RoadManager(factory=f)
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="建连")
        with pytest.raises(TypeError):
            m.call_sync("imgtxt", lambda c: "not-a-coroutine", timeout=5)
        with pytest.raises(ValueError):
            m.call_sync("video", lambda c: (_ for _ in ()).throw(ValueError("sync boom")), timeout=5)
        assert m.call_sync("browse", _ok(), timeout=5) == "ok"
        assert all(r.alive for r in m.roads.values()), "路线程不得被同步抛错打死"
        assert m.roads["imgtxt"].reconnects == 0 and not f.is_broken("imgtxt")
    finally:
        m.stop()

def test_job_timeout_raises_and_queue_continues():
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")

        async def slow(c):
            await asyncio.sleep(30)
            return "slow"

        t0 = time.time()
        with pytest.raises(TimeoutError):
            m.call_sync("browse", slow, timeout=0.2)
        assert time.time() - t0 < 3
        assert m.call_sync("browse", _ok(), timeout=5) == "ok"
    finally:
        m.stop()


def test_stop_releases_all_connections():
    connect, built = make_connect()
    f = roads.ConnectionFactory(connect_fn=connect)
    m = RoadManager(factory=f)
    m.start()
    wait_until(lambda: f.live_count() == 3, what="建连")
    m.stop()
    wait_until(lambda: f.live_count() == 0, timeout=5, what="停机释放连接")
    assert all(c.disconns == 1 for c in built)
    with pytest.raises(roads.RoadHalted):
        m.submit("browse", _ok())


# ---------- 7. server.py 挂接（解散 worker 后任务进路队列） ----------

def test_server_wiring_routes_prefetch_and_manual_download_to_roads(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("server", None)
    importlib.reload(config)          # 原地重载：CACHE 等路径按临时目录重算，roads 持有的引用不变
    server = importlib.import_module("server")
    try:
        assert isinstance(server.ROADS, RoadManager)
        assert not hasattr(server, "_worker_main") and not hasattr(server, "_PREFETCH")
        assert not hasattr(server, "_PF_PENDING") and not hasattr(server, "WORKERS")
        connect, built = make_connect()
        server.ROADS.factory._connect = connect
        connect.state["factory"] = server.ROADS.factory
        server.ROADS.start()
        wait_until(lambda: server.ROADS.factory.live_count() == 3, what="建连")

        # 预抓媒体：pfimg → 图片文本路（bg，受 stop 门控）；pfvid → 视频路（bg）
        server.ROADS.set_cache_stopped(True)
        done = []
        monkeypatch.setattr(server, "_job_pf_media",
                            lambda cl, cid, mid, kind: done.append((kind, cl.tag)) or _done())
        server._pf_enqueue_media(111, 5, "pfimg")
        server._pf_enqueue_media(111, 6, "pfvid")
        # 手动下载：视频路队首、bg=False，stop 期间照走
        monkeypatch.setattr(server, "_job_download", lambda cl, key: done.append(("dl", key, cl.tag)) or _done())
        server._download_enqueue("111_7")
        wait_until(lambda: any(d[0] == "dl" for d in done), timeout=5, what="手动下载在 stop 期间照走")
        dls = [d for d in done if d[0] == "dl"]
        assert len(dls) == 1 and dls[0][1] == "111_7" and dls[0][2].startswith("video-")
        time.sleep(0.3)
        assert not any(d[0] in ("pfimg", "pfvid") for d in done), "stop 期间后台预抓不得派发"
        server.ROADS.set_cache_stopped(False)
        wait_until(lambda: sum(1 for d in done if d[0] in ("pfimg", "pfvid")) == 2, timeout=5, what="恢复后派发")
        kinds = {d[0]: d[1] for d in done if d[0] in ("pfimg", "pfvid")}
        assert kinds["pfimg"].startswith("imgtxt-") and kinds["pfvid"].startswith("video-")
    finally:
        server.ROADS.stop()
        server.EXECUTOR.close()
        monkeypatch.delenv("TGVIEW_CACHE")
        importlib.reload(config)


async def _done():
    return None
