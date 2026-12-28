# -*- coding: utf-8 -*-
"""test_imgtxt_road.py — 图片文本路单元+Mock（REQ-7-1-4 §4；设计 §4 不变量 10、11）。

断言清单：
  1) executor 经按路注入（client_factory(road) → RoadProxy）在图片文本路上扫描/排水：
     全新条目 scan → scan_done → drain → topics → done，图片落盘且只下一次
  2) 扫描断点续跑：排水前 kill（线程死、不写日志）→ 新执行器从 cursor 续扫，已扫未下媒体不丢、不重下
  3) 图片文本路扫描发现视频 → 只登记进视频路队列（register_video 去重），图片文本路不顺手下载
  4) 队列串行：图片文本路同一时刻只跑一个 job

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_imgtxt_road.py
"""
import asyncio
import importlib
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from datetime import datetime

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
import roads  # noqa: E402
from roads import RoadManager, RoadProxy  # noqa: E402
from executor import QueueExecutor  # noqa: E402
from _roads_fake import make_connect, wait_until, FakeClient  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)

CID = 111
TITLE = "频道A"


# ---- 假 Telegram 对象（类名走 duck-typing 分类） ----
class MessageMediaPhoto:
    def __init__(self, size=1000):
        self.photo = types.SimpleNamespace(sizes=[types.SimpleNamespace(size=size)])


class MessageMediaVideo:
    def __init__(self, size=500000, duration=700):
        self.video = types.SimpleNamespace(size=size, duration=duration, width=1, height=1)


class FakeMsg:
    def __init__(self, mid, media=None, text=""):
        self.id = mid
        self.media = media
        self.text = text
        self.date = datetime(2026, 12, 27, 12, 0, 0)
        self.views = None
        self.grouped_id = None


class MediaClient(FakeClient):
    """带媒体行为的假客户端：get_messages(ids=) / 翻页 / download_media 真实落盘。
    pages：按 offset_id 给页的脚本 {None|offset: [msgs]}（无状态，多个执行器可重复翻）。"""

    def __init__(self, tag, msgs, pages=None, delay=0.0):
        super().__init__(tag)
        self.msgs = {m.id: m for m in msgs}
        self.pages = dict(pages or {})
        self.downloads = []                  # (mid, thread_id)
        self.page_calls = []
        self.delay = delay                   # 下载前睡（制造可 kill 的排水窗口）

    async def get_messages(self, peer, ids=None, **kw):
        if ids is not None:
            was_list = isinstance(ids, list)
            id_list = ids if was_list else [ids]
            got = [self.msgs.get(i) for i in id_list]
            return got if was_list else got[0]
        self.page_calls.append(dict(kw))
        key = kw.get("offset_id")
        page = self.pages.get(key, [])
        if callable(page):
            page = await page()
        await asyncio.sleep(0.02)
        return list(page)

    async def download_media(self, msg, file=None, **kw):
        if self.delay:
            await asyncio.sleep(self.delay)
        path = file + ".jpg"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * 1024)
        self.downloads.append((msg.id, threading.get_ident()))
        return path


def make_media_connect(msgs, pages, delay=0.0):
    built = []

    async def connect(road):
        c = MediaClient("%s-%d" % (road, len(built)), msgs, pages if road == "imgtxt" else None, delay=delay)
        built.append(c)
        return c
    connect.built = built
    return connect


def make_ex(manager, tmp, **over):
    async def pager(cid, scope, cursor):
        c = manager.proxy("imgtxt")
        kw = {"limit": 2}
        if cursor:
            kw["offset_id"] = cursor
            kw["max_id"] = cursor
        msgs = list(await c.get_messages(None, **kw) or [])
        # 假页脚本已是旧→新；下一页游标 = 本页最旧 id（与真 pager 语义一致）
        return msgs, (min(m.id for m in msgs) if len(msgs) == 2 else None)

    async def lt(c, p):
        return []

    kw = dict(loop=manager.aux_loop, journal_path=os.path.join(tmp, "queue.json"),
              mirror_dir=os.path.join(tmp, "mirror"), bulk_root=os.path.join(tmp, "bulk"),
              client_factory=lambda road: manager.proxy(road), peer_factory=lambda cid: ("peer", cid),
              pager=pager, list_topics=lt, banned=lambda cid: False,
              pace_img=(0, 0), pace_vid=(0, 0), pace_page=(0, 0),
              dispatch_tick=0.1, poll_s=0.2, rpc_timeout=10.0, idle_timeout=3.0)
    kw.update(over)
    ex = QueueExecutor(**kw)
    ex.start_dispatch()
    return ex


def snap(ex, qid="%d_main" % CID):
    for it in ex.journal.snapshot()["items"]:
        if it["id"] == qid:
            return it
    return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    """返回 start(connect)：用给定假造连函数起一个三路管理器（槽内即 MediaClient）。"""
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    importlib.reload(config)
    managers = []

    def start(connect):
        m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
        m.start()
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        managers.append(m)
        return m, tmp_path
    yield start
    for m in managers:
        m.stop()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def _kill(ex):
    """模拟 kill -9：线程死、不写日志；在跑协程随进程一起消失（取消其在跑的路任务）。"""
    ex.abort_for_test()
    sup = ex._supervisor
    if sup is not None:
        fut = getattr(sup, "fut", None)
        if fut is not None:
            fut.cancel()
        sup.join(2)
    ex._dispatcher.join(2)


# ---------- 1. 按路注入全流程 ----------

def test_executor_runs_on_imgtxt_road_via_proxy_full_cycle(env):
    msgs = [FakeMsg(301, MessageMediaPhoto()), FakeMsg(302, MessageMediaVideo()), FakeMsg(303, None, "正文")]
    m, tmp = env(make_media_connect(msgs, {None: [msgs[0], msgs[1]], 301: [msgs[2]]}))
    ex = make_ex(m, tmp)
    try:
        proxy = asyncio.run(ex._client_for("imgtxt"))
        assert isinstance(proxy, RoadProxy) and proxy.road == "imgtxt", "按路注入：imgtxt → 图片文本路代理"
        ex.add(CID, None, TITLE)
        ex.start()
        wait_until(lambda: (snap(ex) or {}).get("status") == "done", what="条目完成")
        it = snap(ex)
        assert it["phase"] == "done"
        p = it["progress"]
        assert (p["imgs"], p["vids"], p["texts"]) == (1, 1, 1)
        img_client = [c for c in m.factory._slots.values() if c.tag.startswith("imgtxt-")][0]
        vid_client = [c for c in m.factory._slots.values() if c.tag.startswith("video-")][0]
        assert sorted(d[0] for d in img_client.downloads) == [301], "图片经图片文本路客户端"
        assert sorted(d[0] for d in vid_client.downloads) == [302], "视频 lane 走视频路客户端（REQ-7-1-5）"
        # 下载跑在各自路线程上（代理 marshal），不在 executor 线程
        assert all(tid == img_client.thread_id for _, tid in img_client.downloads)
        assert all(tid == vid_client.thread_id for _, tid in vid_client.downloads)
        files = os.listdir(os.path.join(tmp, "bulk", TITLE, "00_主消息流"))
        assert len([f for f in files if f != "posts.md"]) == 2
    finally:
        ex.close()


# ---------- 2. 扫描断点续跑 ----------

def test_scan_resume_from_cursor_no_rescan_no_redownload(env):
    msgs = [FakeMsg(301, MessageMediaPhoto()), FakeMsg(302, MessageMediaPhoto()),
            FakeMsg(303, MessageMediaPhoto())]
    # 第 2 页慢（模拟卡住）：第 1 页游标落盘后 kill → 续跑须从游标续扫、不重下
    pages = {None: [msgs[0], msgs[1]], 301: _slow_page([msgs[2]])}
    m, tmp = env(make_media_connect(msgs, pages))
    ex = make_ex(m, tmp)
    ex.add(CID, None, TITLE)
    ex.start()
    wait_until(lambda: ex.journal.cursor("%d_main" % CID, "main") == 301, what="第 1 页游标落盘")
    _kill(ex)
    ex2 = make_ex(m, tmp)
    try:
        ex2.start()
        wait_until(lambda: (snap(ex2) or {}).get("status") == "done", timeout=20, what="续跑完成")
        it = snap(ex2)
        assert it["progress"]["heads"]["main"] == 303
        img_client = [c for c in m.factory._slots.values() if c.tag.startswith("imgtxt-")][0]
        counts = {}
        for mid, _ in img_client.downloads:
            counts[mid] = counts.get(mid, 0) + 1
        assert all(v == 1 for v in counts.values()), "每张图只下一次（不重下）：%s" % counts
        assert set(counts) == {301, 302, 303}
        # 续扫从游标起：第 2 页请求带 offset_id=301
        assert any(c.get("offset_id") == 301 for c in img_client.page_calls)
    finally:
        ex2.close()


def _slow_page(rows):
    """返回"慢页"协程函数：模拟卡住的翻页 RPC。"""
    async def _page():
        await asyncio.sleep(1.5)
        return list(rows)
    return _page


# ---------- 3. 扫描发现视频 → 登记视频路 ----------

def test_imgtxt_scan_registers_videos_into_video_queue_without_downloading(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("server", None)
    importlib.reload(config)
    server = importlib.import_module("server")
    msgs = [FakeMsg(1, MessageMediaPhoto()), FakeMsg(2, MessageMediaVideo(size=1024)),
            FakeMsg(3, None, "文本")]
    server.ROADS.factory._connect = make_media_connect(msgs, {None: list(msgs)})
    server.ROADS.start()
    m = server.ROADS
    try:
        wait_until(lambda: m.factory.live_count() == 3, what="建连")
        # 图片预抓翻页：一页里有图 + 视频 + 文本（RPC 经图片文本路队列）
        server._pf_walk(CID, None, "img", None, None)
        img_client = [c for c in m.factory._slots.values() if c.tag.startswith("imgtxt-")][0]
        wait_until(lambda: any(d[0] == 1 for d in img_client.downloads), timeout=5, what="图片经图片文本路落盘")
        assert all(d[0] != 2 for d in img_client.downloads), "图片文本路不顺手下载视频"
        assert m.video_registered(CID, 2) is True
        # 同 (cid, mid) 再登记：去重，不重复入队
        assert server._pf_register_video(CID, 2) is False
        # 显式视频预抓也会发现同一视频 → 仍只一份（登记表去重）
        server._pf_enqueue_media(CID, 2, "pfvid")
        assert m.video_registered(CID, 2)
        # 镜像已落盘（文本/行落盘，镜像优先）
        mir = server._mirror_load(CID)
        assert [r["id"] for r in mir["msgs"]["all"]] == [1, 2, 3]
        # 视频路队列里的 job 真跑起来时才下载，且用视频路客户端
        vid_client = [c for c in m.factory._slots.values() if c.tag.startswith("video-")][0]
        wait_until(lambda: any(d[0] == 2 for d in vid_client.downloads), timeout=5, what="视频由视频路下载")
        assert server._media_existing(CID, 1) and server._media_existing(CID, 2)
    finally:
        server.ROADS.stop()
        server.EXECUTOR.close()
        monkeypatch.delenv("TGVIEW_CACHE")
        importlib.reload(config)


def test_register_video_dedup_is_bounded(monkeypatch):
    monkeypatch.setattr(config, "SKIP_CAP", 5)
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=None))
    n = 0
    for mid in range(10):
        if m.register_video(1, mid, lambda: None):
            n += 1
    assert n == 10 and len(m._reg_order) == 5
    assert m.video_registered(1, 9) and not m.video_registered(1, 0)
    assert m.register_video(1, 9, lambda: None) is False


# ---------- 4. 串行 ----------

def test_imgtxt_road_jobs_run_serially(env):
    connect, _built = make_connect()
    m, tmp = env(connect)
    inflight = {"n": 0, "max": 0}

    def job(i):
        async def _j(c):
            inflight["n"] += 1
            inflight["max"] = max(inflight["max"], inflight["n"])
            await asyncio.sleep(0.1)
            inflight["n"] -= 1
            return i
        return _j
    futs = [m.submit("imgtxt", job(i), bg=True) for i in range(4)]
    assert [f.result(timeout=5) for f in futs] == [0, 1, 2, 3]
    assert inflight["max"] == 1
