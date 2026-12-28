# -*- coding: utf-8 -*-
"""test_video_road.py — 视频路单元+Mock（REQ-7-1-5 §4；设计 §4 不变量 9）。

断言清单：
  1) 视频缓存下载走视频路且分片 = VIDEO_PARTS(4)：_iter_download 的 stride/offset 与 4 路一致
  2) .part → 校验 → 原子转正：成功落 {cid}_{mid}.mp4；失败（体量不符）删残件不转正
  3) 手动下载（队首插队）= 硬砍：在跑的后台视频下载被 cancel，.part 删除不转正，future 抛 RoadPreempted，
     手动任务随后完成且 downloads.json 状态一致（done + path）
  4) 手动任务不被手动任务砍；在线播放取块走视频路（非浏览路连接）
  5) /queue stop 后：后台视频缓存不派发，手动下载与在线播放照走

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_video_road.py
"""
import asyncio
import importlib
import json
import logging
import os
import sys
import threading
import time
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
import roads  # noqa: E402
from roads import RoadPreempted  # noqa: E402
from _roads_fake import FakeClient, make_connect, wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)

PART = 256 * 1024
CID, MID_BG, MID_MANUAL, MID_PLAY = 222, 1, 2, 3


def _doc_msg(mid, size, duration=700, title=""):
    """真 telethon 类型（_download_parallel 按 isinstance 判 MessageMediaDocument）。"""
    from telethon.tl.types import Document, DocumentAttributeVideo, MessageMediaDocument
    doc = Document(id=mid, access_hash=mid * 7, file_reference=b"fr", date=None,
                   mime_type="video/mp4", size=size, dc_id=2,
                   attributes=[DocumentAttributeVideo(duration=duration, w=1, h=1)])
    return types.SimpleNamespace(id=mid, media=MessageMediaDocument(document=doc), text=title,
                                 input_chat=None, date=None, views=None, grouped_id=None, reply_to=None)


class VideoClient(FakeClient):
    """视频假客户端：_iter_download 按 stride 产出分片（可注入慢速/挂起），download_media 回退落盘。"""

    def __init__(self, tag, msgs, slow=False, chunk_delay=0.0, hang=False, cut_after=None, raise_after=None):
        super().__init__(tag)
        self.msgs = {m.id: m for m in msgs}
        self.downloads = []
        self.iters = []            # (offset, stride, chunk_size) 记录
        self.slow = slow
        self.chunk_delay = chunk_delay
        self.hang = hang
        self.cut_after = cut_after    # 每条 lane 最多产出的分片数
        self.raise_after = raise_after  # 产 N 片后抛错（模拟断线）

    async def get_messages(self, peer, ids=None, **kw):
        if ids is None:
            return []
        return self.msgs.get(ids if not isinstance(ids, list) else ids[0])

    async def _iter_download(self, location, offset=0, stride=PART, chunk_size=PART,
                             request_size=PART, file_size=0, msg_data=None, **kw):
        self.iters.append((offset, stride, chunk_size))
        total = max(1, (file_size + chunk_size - 1) // chunk_size)
        i = offset // chunk_size
        step = max(1, stride // chunk_size)
        produced = 0
        while i < total:
            if self.cut_after is not None and produced >= self.cut_after:
                return
            n = min(chunk_size, file_size - i * chunk_size)
            if self.hang:
                await asyncio.sleep(3600)
            elif self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            yield b"\0" * n
            produced += 1
            if self.raise_after is not None and produced >= self.raise_after:
                raise ConnectionError("proxy dropped transfer")
            i += step

    async def download_media(self, msg, file=None, **kw):
        path = file + ".jpg"
        with open(path, "wb") as f:
            f.write(b"x" * 1024)
        self.downloads.append((msg.id, threading.get_ident()))
        return path


def make_video_connect(msgs, **client_kw):
    built = []

    async def connect(road):
        c = VideoClient("%s-%d" % (road, len(built)), msgs, **client_kw) if road == "video" \
            else FakeClient("%s-%d" % (road, len(built)))
        built.append(c)
        return c
    connect.built = built
    return connect


@pytest.fixture
def srv(tmp_path, monkeypatch):
    """临时缓存目录 + 假连接的 server 模块（ROADS 已启动）。"""
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("app", None)
    importlib.reload(config)
    server = importlib.import_module("app")
    # 单测不跑真 ffprobe（假视频是零字节）：完验换宽松校验，转正/残件逻辑照旧
    server._verify_media = lambda p: (True, "")
    yield server, tmp_path
    server.ROADS.stop()
    server.EXECUTOR.close()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def _start(server, msgs, **client_kw):
    server.ROADS.factory._connect = make_video_connect(msgs, **client_kw)
    server.ROADS.start()
    wait_until(lambda: server.ROADS.factory.live_count() == 3, what="建连")


def _video_client(server):
    return [c for c in server.ROADS.factory._slots.values() if c.tag.startswith("video-")][0]


# ---------- 1/2. 分片 4 + 转正 ----------

def test_video_cache_download_uses_video_road_with_four_parts_and_promotes(srv):
    server, tmp = srv
    size = PART * 8
    _start(server, [_doc_msg(MID_BG, size)])
    fut = server.ROADS.submit("video", lambda c: server._job_pf_media(c, CID, MID_BG, "pfvid"), bg=True)
    fut.result(timeout=10)
    vc = _video_client(server)
    # 4 路 stride：首个 _iter_download offset=0，stride=4*PART；lane 数 = 4
    first = [i for i in vc.iters if i[0] == 0]
    assert first and first[0][1] == PART * config.VIDEO_PARTS == PART * 4
    assert len(vc.iters) == 4, "分片并发 = 4"
    target = os.path.join(tmp, f"{CID}_{MID_BG}.mp4")
    assert os.path.exists(target) and os.path.getsize(target) == size
    assert server._media_existing(CID, MID_BG) == target
    assert not os.path.exists(os.path.join(tmp, f"{CID}_{MID_BG}.part"))


def test_video_cache_transfer_failure_removes_part_and_does_not_promote(srv):
    server, tmp = srv
    size = PART * 8
    _start(server, [_doc_msg(MID_BG, size)], raise_after=1)   # 每条 lane 产 1 片后断线
    with pytest.raises(Exception):
        server.ROADS.call_sync(
            "video", lambda c: server._download_video_cached(c, _doc_msg(MID_BG, size),
                                                             os.path.join(str(tmp), f"{CID}_{MID_BG}"),
                                                             server._verify_media), timeout=15)
    assert not [f for f in os.listdir(tmp) if "part" in f], "失败删残件、不转正"
    assert not server._media_existing(CID, MID_BG)
    assert server.ROADS.factory.live_count() == 3


# ---------- 3. 插队硬砍 ----------

def test_manual_download_preempts_running_background_video_deletes_part_and_state_valid(srv):
    server, tmp = srv
    size = PART * 40       # 10 MB：慢速分片保证插队时在跑
    _start(server, [_doc_msg(MID_BG, size), _doc_msg(MID_MANUAL, PART * 2)], chunk_delay=0.05)
    # 后台视频缓存（慢）
    bg_fut = server.ROADS.submit("video", lambda c: server._job_pf_media(c, CID, MID_BG, "pfvid"), bg=True,
                                 on_cancel=lambda: server._remove_cached_part(os.path.join(str(tmp), f"{CID}_{MID_BG}")))
    wait_until(lambda: _video_client(server).iters, timeout=5, what="后台视频开跑")
    wait_until(lambda: os.path.exists(os.path.join(tmp, f"{CID}_{MID_BG}.part")), timeout=5, what=".part 出现")
    # 手动下载：入队 → 视频路队首 → 硬砍在跑后台任务
    key = f"{CID}_{MID_MANUAL}"
    server.TASKS[key] = {"id": key, "chat": CID, "mid": MID_MANUAL, "name": key + ".mp4", "out": str(tmp),
                         "status": "queued", "progress": 0, "done": 0, "total": 0, "path": "", "size": 0,
                         "message": "", "created": time.time()}
    server._save_tasks()
    server._download_enqueue(key)
    with pytest.raises(RoadPreempted):
        bg_fut.result(timeout=10)
    wait_until(lambda: server.TASKS[key]["status"] == "done", timeout=10, what="手动下载完成")
    assert not os.path.exists(os.path.join(tmp, f"{CID}_{MID_BG}.part")), "在跑未完成 .part 已删、不转正"
    assert not server._media_existing(CID, MID_BG)
    t = server.TASKS[key]
    assert t["status"] == "done" and os.path.exists(t["path"]) and t["progress"] == 1
    # 状态文件一致：downloads.json 落盘 done（任务收尾的 _save_tasks 在状态更新之后，等它落盘）
    def _file_status():
        try:
            with open(os.path.join(tmp, "downloads.json"), encoding="utf-8") as f:
                return [r for r in json.load(f) if r["id"] == key][0]["status"]
        except Exception:
            return None
    wait_until(lambda: _file_status() == "done", timeout=5, what="downloads.json 落盘 done")
    assert _file_status() == "done"


def test_manual_task_is_not_preempted_by_another_manual_task(srv):
    server, tmp = srv
    _start(server, [_doc_msg(MID_MANUAL, PART * 6), _doc_msg(MID_PLAY, PART * 2)], chunk_delay=0.05)
    for mid in (MID_MANUAL, MID_PLAY):
        key = f"{CID}_{mid}"
        server.TASKS[key] = {"id": key, "chat": CID, "mid": mid, "name": key + ".mp4", "out": str(tmp),
                             "status": "queued", "progress": 0, "done": 0, "total": 0, "path": "", "size": 0,
                             "message": "", "created": time.time()}
    server._download_enqueue(f"{CID}_{MID_MANUAL}")
    wait_until(lambda: _video_client(server).iters, timeout=5, what="第一个手动任务开跑")
    server._download_enqueue(f"{CID}_{MID_PLAY}")
    wait_until(lambda: all(server.TASKS[f"{CID}_{m}"]["status"] == "done" for m in (MID_MANUAL, MID_PLAY)),
               timeout=15, what="两个手动任务都完成")


# ---------- 4. 在线播放取块走视频路 ----------

def test_online_stream_chunks_come_from_video_road_connection(srv):
    server, tmp = srv
    size = PART * 6
    msg = _doc_msg(MID_PLAY, size)
    _start(server, [msg])
    chunks = []
    main_tid = threading.get_ident()

    class Pipe:
        def write(self, data):
            chunks.append((len(data), threading.get_ident()))
    server._stream_online(CID, MID_PLAY, None, Pipe(), msg=msg, timeout=30)
    assert sum(n for n, _ in chunks) == size, "按序写完整段"
    vc = _video_client(server)
    assert vc.iters and vc.iters[0][1] == PART * config.VIDEO_PARTS, "取块走视频路分片 4"
    assert all(tid != main_tid for _, tid in chunks), "写管道发生在视频路线程"


# ---------- 5. stop 门控 ----------

def test_queue_stop_pauses_background_video_but_manual_and_stream_pass(srv):
    server, tmp = srv
    _start(server, [_doc_msg(MID_BG, PART * 2), _doc_msg(MID_MANUAL, PART * 2), _doc_msg(MID_PLAY, PART * 2)])
    server.ROADS.set_cache_stopped(True)

    async def bg(c):
        return "bg"
    f_bg = server.ROADS.submit("video", bg, bg=True)
    time.sleep(0.3)
    assert not f_bg.done(), "stop 期间后台视频缓存不派发"

    class Pipe:
        def write(self, data):
            pass
    server._stream_online(CID, MID_PLAY, None, Pipe(), timeout=30)   # 在线播放照走
    key = f"{CID}_{MID_MANUAL}"
    server.TASKS[key] = {"id": key, "chat": CID, "mid": MID_MANUAL, "name": key + ".mp4", "out": str(tmp),
                         "status": "queued", "progress": 0, "done": 0, "total": 0, "path": "", "size": 0,
                         "message": "", "created": time.time()}
    server._download_enqueue(key)
    wait_until(lambda: server.TASKS[key]["status"] == "done", timeout=10, what="手动下载照走")
    server.ROADS.set_cache_stopped(False)
    assert f_bg.result(timeout=5) == "bg"
