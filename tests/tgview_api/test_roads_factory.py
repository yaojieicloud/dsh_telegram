# -*- coding: utf-8 -*-
"""test_roads_factory.py — 连接工厂与保险丝单测（REQ-7-1-2 §4；设计 §4 不变量 1、4、12）。

断言清单：
  1) 工厂 3 具名槽启动各建一次、终身持有；重复 get_client(road) 复用同一实例不新建
  2) 未知槽键 → ValueError + 大声告警，且不新建底层连接
  3) 同槽重复造新（第 4 连接来源）→ 保险丝拒绝 + 告警 + 只停该槽那一路（halted），其余两路照跑、进程不退出
  4) 槽内换人：旧 client 先 disconnect、引用丢弃后才在同槽建新；任意时刻活连接 ≤ 3、同槽 ≤ 1
  5) 连续 10 次 429 → 整服务标记停信号（reason=rate_limit_429，T 取 FloodWaitError.seconds / 退避封顶 60）；
     非 429 成功清零连续计数；未达阈值仅 circuit_open 短暂退避
  6) cache_stopped=true：imgtxt/video 后台任务不派发，手动任务与浏览路照走；start 后恢复

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_roads_factory.py
"""
import asyncio
import logging
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
import roads  # noqa: E402
from roads import ConnectionFactory, RoadManager, RoadHalted, RoadProxy  # noqa: E402
from _roads_fake import make_connect, FloodWaitError, wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)


@pytest.fixture
def halts():
    got = []
    roads.set_halt_hook(lambda reason, t: got.append((reason, t)))
    yield got
    roads.set_halt_hook(None)


def _run(coro):
    return asyncio.run(coro)


# ---------- 1. 单例槽 ----------

def test_factory_creates_three_slots_and_reuses_singletons():
    connect, built = make_connect()

    async def body():
        f = ConnectionFactory(connect_fn=connect)
        connect.state["factory"] = f
        for r in roads.ROADS:
            await f.replace(r)
        return f

    f = _run(body())
    assert f.built == 3 and f.live_count() == 3
    assert len(built) == 3
    for r in roads.ROADS:
        assert f.get_client(r) is f.get_client(r), "重复取连接须复用单例"
    assert {c.tag.split("-")[0] for c in built} == set(roads.ROADS)
    # 单例按槽归属：imgtxt 槽里就是 imgtxt 那个 client
    assert f.get_client("imgtxt").tag.startswith("imgtxt-")
    assert f.get_client("browse").tag.startswith("browse-")


# ---------- 2. 未知槽键 ----------

def test_unknown_slot_key_rejected_with_alert_and_no_connection():
    connect, built = make_connect()
    f = ConnectionFactory(connect_fn=connect)

    async def body():
        await f.replace("video")
        for bad in ("fetch", "fourth", "", None):
            with pytest.raises(ValueError):
                f.get_client(bad)
            with pytest.raises(ValueError):
                await f._build(bad)

    _run(body())
    assert len(built) == 1, "未知槽键不得新建底层连接"
    assert f.fuse_tripped is True
    assert f.alerts and "保险丝" in f.alerts[0]
    assert f.live_count() == 1


# ---------- 3. 第 4 保险丝：只停该路 ----------

def test_fourth_connection_fuse_refuses_alerts_and_halts_only_that_road():
    connect, built = make_connect()
    alerts = []
    f = ConnectionFactory(connect_fn=connect, alert=alerts.append)
    connect.state["factory"] = f
    m = RoadManager(factory=f)
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="三槽建连")

        async def ok(c):
            return c.tag

        # 三路都能干活
        for r in roads.ROADS:
            assert m.call_sync(r, ok, timeout=5).startswith(r)

        # 同槽重复造新 = 第 4 连接来源（bug 绕过工厂）
        with pytest.raises(RoadHalted):
            _run(f._build("video"))
        assert f.fuse_tripped and any("保险丝" in a for a in alerts)
        assert "video" in f.halted
        assert f.live_count() == 3, "拒绝后活连接数不变（仍 3，没有第 4 个）"

        # 该路 halted、拒收新工作；其余两路照跑、进程不退出
        wait_until(lambda: m.states()["video"] == "halted", what="video 路 halted")
        with pytest.raises(RoadHalted):
            m.call_sync("video", ok, timeout=5)
        assert m.call_sync("imgtxt", ok, timeout=5).startswith("imgtxt")
        assert m.call_sync("browse", ok, timeout=5).startswith("browse")
        assert m.states()["imgtxt"] in ("idle", "working")
        assert m.states()["browse"] in ("idle", "working")
        assert len(built) == 3
    finally:
        m.stop()


def test_manager_submit_unknown_road_goes_through_fuse():
    connect, built = make_connect()
    f = ConnectionFactory(connect_fn=connect)
    m = RoadManager(factory=f)
    with pytest.raises(ValueError):
        m.submit("fetch", lambda c: None)
    assert f.fuse_tripped and f.alerts


# ---------- 4. 槽内换人 ----------

def test_replace_closes_old_drops_ref_then_builds_new_never_two_live():
    connect, built = make_connect()
    f = ConnectionFactory(connect_fn=connect)
    connect.state["factory"] = f

    async def body():
        old = await f.replace("imgtxt")
        assert f.is_broken("imgtxt") is False
        f.mark_broken("imgtxt")
        assert f.is_broken("imgtxt")
        new = await f.replace("imgtxt")
        return old, new

    old, new = _run(body())
    assert old is not new
    assert old.disconns == 1 and old.connected is False, "旧 client 须先断开"
    assert f.get_client("imgtxt") is new
    assert f.is_broken("imgtxt") is False, "换人成功后清断标"
    assert f.built == 2 and f.live_count() == 1
    assert len(built) == 2


def test_close_slot_releases_client():
    connect, built = make_connect()
    f = ConnectionFactory(connect_fn=connect)

    async def body():
        await f.replace("browse")
        await f.close("browse")

    _run(body())
    assert f.live_count() == 0 and built[0].disconns == 1


# ---------- 5. 429 政策 ----------

def _flood_job(seconds):
    async def job(c):
        raise FloodWaitError(seconds)
    return job


def _ok_job():
    async def job(c):
        return "ok"
    return job


def test_ten_consecutive_429_triggers_service_halt_with_floodwait_seconds(halts):
    connect, built = make_connect()
    m = RoadManager(factory=ConnectionFactory(connect_fn=connect), backoff=(0.01,) * 4)
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        limit = config.WATCHDOG_429_MAX_CONSECUTIVE
        assert limit == 10
        for i in range(limit - 1):
            with pytest.raises(FloodWaitError):
                m.call_sync("imgtxt", _flood_job(0), timeout=5)
        assert halts == [], "未达阈值不触发整服务停"
        assert m.roads["imgtxt"].consecutive_429 == limit - 1
        with pytest.raises(FloodWaitError):
            m.call_sync("imgtxt", _flood_job(37), timeout=5)
        assert halts == [("rate_limit_429", 37)], "第 10 次连续 429 → 标记停，T 取 FloodWaitError.seconds"
        assert m.roads["imgtxt"].halt_requested is True
    finally:
        roads.set_halt_hook(None)
        m.stop()


def test_ten_consecutive_429_without_wait_falls_back_to_backoff_capped_60(halts, monkeypatch):
    monkeypatch.setattr(config, "WATCHDOG_429_MAX_CONSECUTIVE", 3)
    connect, built = make_connect()
    f = ConnectionFactory(connect_fn=connect)
    m = RoadManager(factory=f, backoff=(0.01, 0.02, 0.03, 0.04))
    m.start()
    try:
        wait_until(lambda: f.live_count() == 3, what="建连")
        for _ in range(3):
            with pytest.raises(FloodWaitError):
                m.call_sync("video", _flood_job(0), timeout=5)
        # 都没给等待时间：按冻结退避序列取值（第 n 次 → 序列第 min(n,4) 项）
        assert halts == [("rate_limit_429", config.RECONNECT_BACKOFF[min(3, len(config.RECONNECT_BACKOFF)) - 1])]
        assert halts[0][1] == 30
        # 真实阈值口径：第 10 次连续 429 → 序列末项封顶 60s（T 只看第几次，与阈值无关）
        r = m.roads["imgtxt"]
        r.consecutive_429 = 9
        r._note_429(0)
        assert halts[-1] == ("rate_limit_429", 60)
    finally:
        roads.set_halt_hook(None)
        m.stop()


def test_non_429_success_resets_consecutive_counter_and_below_threshold_is_circuit_open(halts, monkeypatch):
    monkeypatch.setattr(config, "WATCHDOG_429_MAX_CONSECUTIVE", 4)
    connect, built = make_connect()
    m = RoadManager(factory=ConnectionFactory(connect_fn=connect), backoff=(0.01,) * 4)
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        r = m.roads["browse"]
        for _ in range(3):
            with pytest.raises(FloodWaitError):
                m.call_sync("browse", _flood_job(0), timeout=5)
        assert r.consecutive_429 == 3 and r.state == "circuit_open"
        assert m.call_sync("browse", _ok_job(), timeout=5) == "ok"
        assert r.consecutive_429 == 0, "非 429 成功清零"
        for _ in range(3):
            with pytest.raises(FloodWaitError):
                m.call_sync("browse", _flood_job(0), timeout=5)
        assert halts == [], "清零后再 3 次未达阈值 4，不整服务停"
        # 其他路计数独立
        assert m.roads["imgtxt"].consecutive_429 == 0
    finally:
        roads.set_halt_hook(None)
        m.stop()


def test_flood_wait_T_extraction_supports_retry_after_and_value_attr():
    class ValueOnly(Exception):
        """旧版 telethon FloodWaitError 把秒数放 .value：按类名识别后兼容读取。"""
        value = 7

    ValueOnly.__name__ = "FloodWaitError"
    assert roads.flood_wait_seconds(FloodWaitError(9)) == 9
    assert roads.flood_wait_seconds(ValueOnly()) == 7
    assert roads.flood_wait_seconds(RuntimeError("429 Too Many Requests; Retry-After: 33")) == 33
    assert roads.flood_wait_seconds(RuntimeError("boom")) is None
    assert roads.flood_wait_seconds(RuntimeError("seconds=5")) is None, "非 FloodWait 类不读 seconds"
    try:
        try:
            raise FloodWaitError(5)
        except Exception as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as wrapped:
        assert roads.flood_wait_seconds(wrapped) == 5, "沿 __cause__ 链找 FloodWait"


# ---------- 6. cache_stopped 门控 ----------

def test_cache_stopped_gates_background_jobs_but_manual_and_browse_pass():
    connect, built = make_connect()
    m = RoadManager(factory=ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        m.set_cache_stopped(True)
        assert m.cache_stopped is True

        async def tag(c):
            return c.tag

        bg_img = m.submit("imgtxt", tag, bg=True)
        bg_vid = m.submit("video", tag, bg=True)
        browse = m.submit("browse", tag, bg=True)       # 浏览路不受 stop 影响
        manual = m.submit("video", tag, bg=False, front=True)  # 手动下载/播放照走
        assert manual.result(timeout=5).startswith("video")
        assert browse.result(timeout=5).startswith("browse")
        import time
        time.sleep(0.6)
        assert not bg_img.done() and not bg_vid.done(), "cache_stopped 时后台缓存任务不得派发"
        assert m.states()["imgtxt"] == "idle" and m.states()["video"] == "idle"

        m.set_cache_stopped(False)
        assert bg_img.result(timeout=5).startswith("imgtxt")
        assert bg_vid.result(timeout=5).startswith("video")
    finally:
        m.stop()


def test_proxy_marshal_runs_on_owning_road_loop():
    connect, built = make_connect()
    m = RoadManager(factory=ConnectionFactory(connect_fn=connect))
    m.start()
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        proxy = m.proxy("video")
        assert isinstance(proxy, RoadProxy)

        async def body():
            tag, tid, loop = await proxy.where()            # 方法形态
            resp = await proxy(object())                    # Request 调用形态 client(Request)
            return tag, tid, loop, resp

        tag, tid, loop, resp = asyncio.run(body())
        assert tag.startswith("video")
        assert loop is m.loop("video"), "代理调用须跑在视频路自己的 loop 上"
        assert tid != threading_get(), "不在调用方线程执行"
        assert resp == ("resp", resp[1]) and resp[1] is not None
        assert proxy.is_connected() is True
    finally:
        m.stop()


def threading_get():
    import threading
    return threading.get_ident()
