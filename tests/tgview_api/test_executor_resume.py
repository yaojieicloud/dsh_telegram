# -*- coding: utf-8 -*-
"""test_executor_resume.py — executor 按路注入后的断点续跑回归（REQ-7-1-6 §4；设计 §4 不变量 10、11、12）。

全部跑在真实 QueueExecutor + 三路栈（RoadProxy 注入）上，Telegram 换假客户端。

断言清单：
  1) 排水期 kill（线程死 + 在跑协程取消）→ 新执行器从 phase=drain 续跑：镜像−磁盘推导，已转正不重下
  2) 扫描期 kill → 从 cursor 续扫（不重头），已扫未下媒体不丢
  3) /queue stop（cache_stopped）→ 执行器停派发、后台路任务不派发；start → 续跑完成；期间手动任务照走
  4) v1 queue.json 向后兼容：零参 client_factory 与按路工厂都能驱动同一状态机（schema 不变）
  5) drain 幂等：再次 start 已 done 条目只做增量核对，不重下

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_executor_resume.py
"""
import asyncio
import importlib
import json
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
from roads import RoadManager  # noqa: E402
from executor import QueueExecutor  # noqa: E402
from test_imgtxt_road import (FakeMsg, MessageMediaPhoto, MessageMediaVideo,  # noqa: E402
                              make_media_connect, make_ex, _kill)
from _roads_fake import wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)
CID = 444
TITLE = "续跑频道"
QID = "%d_main" % CID


def snap(ex, qid=QID):
    for it in ex.journal.snapshot()["items"]:
        if it["id"] == qid:
            return it
    return None


def _msgs():
    return [FakeMsg(501, MessageMediaPhoto(), "图一"), FakeMsg(502, MessageMediaPhoto(), "图二"),
            FakeMsg(503, MessageMediaVideo(size=1024), "视频"), FakeMsg(504, None, "正文")]


def _pages(msgs, slow_second=False):
    def second():
        async def _p():
            if slow_second:
                await asyncio.sleep(1.2)
            return [msgs[2], msgs[3]]
        return _p
    return {None: [msgs[0], msgs[1]], 501: second()}


@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    importlib.reload(config)
    holders = []

    def start(msgs=None, slow_second=False, delay=0.0):
        msgs = msgs or _msgs()
        m = RoadManager(factory=roads.ConnectionFactory(
            connect_fn=make_media_connect(msgs, _pages(msgs, slow_second), delay=delay)))
        m.start()
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        holders.append(m)
        return m, tmp_path
    yield start
    for m in holders:
        m.stop()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def _img_client(m):
    return [c for c in m.factory._slots.values() if c.tag.startswith("imgtxt-")][0]


def _counts(*clients):
    out = {}
    for c in clients:
        for mid, _ in c.downloads:
            out[mid] = out.get(mid, 0) + 1
    return out


# ---------- 1. 排水期 kill ----------

def test_kill_mid_drain_recovers_without_redownload(stack):
    m, tmp = stack(delay=0.4)             # 每个下载 0.4s：保证 kill 落在排水中
    ex = make_ex(m, tmp)
    ex.add(CID, None, TITLE)
    ex.start()
    # 等排水真正开始（至少一个媒体落盘）再 kill
    # 等至少一个媒体真正转正（非 .part）再 kill
    import glob
    bulk_dir = os.path.join(tmp, "bulk", TITLE, "00_主消息流")

    def promoted():
        return {int(os.path.basename(p).split("_")[0]) for p in glob.glob(os.path.join(bulk_dir, "*"))
                if ".part" not in os.path.basename(p) and os.path.basename(p) != "posts.md"}
    wait_until(lambda: len(promoted()) >= 1, timeout=15, what="首个媒体转正")
    promoted_at_kill = promoted()
    _kill(ex)
    assert snap(ex)["status"] in ("running", "pending"), "kill 落在排水期（条目尚未完成）"
    ex2 = make_ex(m, tmp)
    try:
        ex2.start()
        wait_until(lambda: (snap(ex2) or {}).get("status") == "done", timeout=30, what="续跑完成")
        it = snap(ex2)
        assert it["phase"] == "done" and it["progress"]["errors"] == 0
        counts = _counts(*[c for c in m.factory._slots.values()])
        assert set(counts) == {501, 502, 503}, counts
        assert all(counts[mid] == 1 for mid in promoted_at_kill), \
            "已转正的媒体不重下：promoted=%s counts=%s" % (promoted_at_kill, counts)
        assert all(v <= 2 for v in counts.values())
        # 续跑从 drain 相起步：不再翻第 1 页（pager 带不带 offset 都不该再出现第 1 页请求）
        first_page_calls = [c for c in _img_client(m).page_calls if "offset_id" not in c]
        assert len(first_page_calls) <= 1, "kill 后不重扫：%s" % first_page_calls
    finally:
        ex2.close()


# ---------- 2. 扫描期 kill ----------

def test_kill_during_scan_resumes_from_cursor(stack):
    msgs = _msgs()
    m, tmp = stack(msgs, slow_second=True)
    ex = make_ex(m, tmp)
    ex.add(CID, None, TITLE)
    ex.start()
    wait_until(lambda: ex.journal.cursor("%d_main" % CID, "main") == 501, what="第 1 页游标落盘")
    _kill(ex)
    assert not _img_client(m).downloads, "扫描期 kill：尚未排水"
    ex2 = make_ex(m, tmp)
    try:
        ex2.start()
        wait_until(lambda: (snap(ex2) or {}).get("status") == "done", timeout=30, what="续跑完成")
        assert snap(ex2)["progress"]["heads"]["main"] == 504
        calls = _img_client(m).page_calls
        assert sum(1 for c in calls if "offset_id" not in c) == 1, "只翻过一次第 1 页（不重头）"
        assert any(c.get("offset_id") == 501 for c in calls)
        counts = _counts(*[c for c in m.factory._slots.values()])
        assert counts == {501: 1, 502: 1, 503: 1}, "已扫未下媒体不丢、各只下一次"
    finally:
        ex2.close()


# ---------- 3. stop 门控与恢复 ----------

def test_queue_stop_pauses_cache_consumption_and_start_resumes(stack):
    msgs = _msgs()
    m, tmp = stack(msgs, slow_second=True)
    import app as server                      # 服务模块（FastAPI 迁移后业务在 app.py）
    try:
        server.ROADS = m                       # 挂接辅助走本测试的三路栈
        ex = make_ex(m, tmp)
        server.EXECUTOR = ex
        ex.add(CID, None, TITLE)
        ex.start()
        wait_until(lambda: ex.journal.cursor("%d_main" % CID, "main") == 501, what="第 1 页游标落盘")
        assert server._queue_set_cache_stopped(True) is True
        assert server._queue_frozen_fields()["cache_stopped"] is True
        assert ex.journal.state == "stopped"
        time.sleep(1.5)                        # 慢页在此期间返回：被停的执行器不得继续排水
        assert not _img_client(m).downloads, "stop 后后台缓存不再排水"
        assert set(server._queue_frozen_fields()["roads"]) == {"imgtxt", "video", "browse"}
        # stop 期间手动任务照走（视频路队首、bg=False）
        async def manual(c):
            return "manual-ok"
        got = m.call_sync("video", manual, timeout=5, bg=False, front=True)
        assert got == "manual-ok"
        assert server._queue_set_cache_stopped(False) is False
        assert ex.journal.state == "running"
        wait_until(lambda: (snap(ex) or {}).get("status") == "done", timeout=30, what="恢复后续跑完成")
        counts = _counts(*[c for c in m.factory._slots.values()])
        assert counts == {501: 1, 502: 1, 503: 1}, "恢复后各媒体只下一次"
        # 注：续扫恰停在"下一页为空"的游标时 heads 不回填（executor 既有边界，不影响数据：下次增量核对会补）
    finally:
        ex.close()


# ---------- 4/5. v1 兼容 + 幂等 ----------

def test_zero_arg_factory_still_works_and_requeue_is_idempotent(tmp_path):
    """零参 client_factory（REQ-1 单测口径）仍可驱动同一状态机；done 条目重跑只增量核对、不重下。"""
    sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))
    import test_executor as T
    client = T.FakeClient(T.std_msgs())
    ex, loop, th = T.make_ex(tmp_path, client, T.FakePager(T.std_pages()))
    try:
        ex.add(T.CID, None, T.TITLE)
        ex.start()
        T.wait_until(lambda: (T.snap_item(ex) or {}).get("status") == "done")
        before = dict(T.download_counts(client))
        ex.add(T.CID, None, T.TITLE)          # 再加同条目 = 重试/增量核对
        T.wait_until(lambda: (T.snap_item(ex) or {}).get("status") == "done")
        assert T.download_counts(client) == before, "done 条目重跑不重下"
    finally:
        T.kill_ex(ex, loop, th)


def test_queue_json_schema_unchanged_after_road_injection(stack):
    m, tmp = stack()
    ex = make_ex(m, tmp)
    ex.add(CID, None, TITLE)
    ex.start()
    try:
        wait_until(lambda: (snap(ex) or {}).get("status") == "done", timeout=30, what="完成")
        with open(os.path.join(tmp, "queue.json"), encoding="utf-8") as f:
            doc = json.load(f)
        assert isinstance(doc, dict) and doc.get("version") == 2, "queue.json v2 schema 不变"
        it = doc["items"][0]
        for k in ("id", "cid", "topic", "title", "status", "phase", "progress"):
            assert k in it, k
        assert isinstance(it.get("progress"), dict) and "run" in it["progress"] or "run" in it, "run 计数仍在"
        assert "roads" not in it and "road" not in it, "不往状态文件塞路信息（schema 不变、不迁移）"
    finally:
        ex.close()
