# -*- coding: utf-8 -*-
"""test_video_preempt.py — 视频路 E2E（REQ-7-1-5 §4；@pytest.mark.e2e，临时缓存目录 + 最小 mock）。

场景（真实 server 模块 + 三路栈，仅 Telegram 换假客户端）：
  1) 后台视频缓存（图片文本路扫描登记 → 视频路队列）正在分片下载
  2) 用户手动下载另一视频 → 视频路队首插队 → 硬砍在跑后台任务：.part 删除不转正
  3) 手动任务完成：downloads.json 落盘 done；视频路连接被两条路径复用（始终 3 条连接）
  4) 在线播放取块走视频路，分片 = VIDEO_PARTS

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest -m e2e tests/e2e/test_video_preempt.py
"""
import importlib
import json
import os
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tgview_api"))     # 复用单元测试的假件
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
import roads  # noqa: E402
from roads import RoadPreempted  # noqa: E402
from test_video_road import _doc_msg, make_video_connect, PART  # noqa: E402
from _roads_fake import wait_until  # noqa: E402

pytestmark = pytest.mark.e2e

CID, MID_BG, MID_MANUAL, MID_PLAY = 333, 11, 12, 13


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("app", None)
    importlib.reload(config)
    srv = importlib.import_module("app")
    srv._verify_media = lambda p: (True, "")      # 假视频零字节：不跑真 ffprobe
    yield srv, tmp_path
    srv.ROADS.stop()
    srv.EXECUTOR.close()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def test_e2e_manual_download_preempts_background_hard_cut_and_state_consistent(server):
    srv, tmp = server
    size_bg, size_manual, size_play = PART * 60, PART * 2, PART * 8
    srv.ROADS.factory._connect = make_video_connect(
        [_doc_msg(MID_BG, size_bg), _doc_msg(MID_MANUAL, size_manual), _doc_msg(MID_PLAY, size_play)],
        chunk_delay=0.03)
    srv.ROADS.start()
    wait_until(lambda: srv.ROADS.factory.live_count() == 3, what="三路建连")
    assert srv.ROADS.factory.built == 3

    # 1) 图片文本路扫描发现视频 → 登记进视频路队列（后台缓存）
    assert srv._pf_register_video(CID, MID_BG) is True
    bg_base = os.path.join(str(tmp), f"{CID}_{MID_BG}")
    part = bg_base + ".part"
    wait_until(lambda: os.path.exists(part), timeout=10, what="后台视频开始落 .part")
    wait_until(lambda: os.path.getsize(part) >= PART, timeout=10, what="已有分片写入")

    # 2) 手动下载：/download 入队 → 视频路队首 → 硬砍
    key = f"{CID}_{MID_MANUAL}"
    srv.TASKS[key] = {"id": key, "chat": CID, "mid": MID_MANUAL, "name": key + ".mp4", "out": str(tmp),
                      "status": "queued", "progress": 0, "done": 0, "total": 0, "path": "", "size": 0,
                      "message": "", "created": time.time()}
    srv._save_tasks()
    srv._download_enqueue(key)
    wait_until(lambda: srv.TASKS[key]["status"] == "done", timeout=15, what="手动下载完成")
    assert not os.path.exists(part), "在跑后台 .part 已被硬砍删除、不转正"
    assert not srv._media_existing(CID, MID_BG)
    # 3) 状态文件一致（任务收尾才 _save_tasks，等它落盘）
    def _rows():
        with open(os.path.join(tmp, "downloads.json"), encoding="utf-8") as f:
            return {r["id"]: r for r in json.load(f)}
    wait_until(lambda: _rows()[key]["status"] == "done", timeout=5, what="downloads.json 落盘 done")
    rows = _rows()
    assert rows[key]["status"] == "done" and rows[key]["progress"] == 1
    assert os.path.getsize(rows[key]["path"]) == size_manual
    assert srv.ROADS.factory.live_count() == 3 and srv.ROADS.factory.built == 3, "始终只有 3 条连接"

    # 4) 在线播放取块走视频路（分片 4），写管道发生在视频路线程
    chunks = []
    main_tid = threading.get_ident()

    class Pipe:
        def write(self, data):
            chunks.append((len(data), threading.get_ident()))
    srv._stream_online(CID, MID_PLAY, None, Pipe(), timeout=30)
    assert sum(n for n, _ in chunks) == size_play
    assert all(tid != main_tid for _, tid in chunks)
    vc = [c for c in srv.ROADS.factory._slots.values() if c.tag.startswith("video-")][0]
    # 播放取块：8 片 → 4 路 stride=4*PART（iters 末 4 条属本次播放；前面是手动下载的 2 路）
    assert len(vc.iters) >= 4 and all(s == PART * config.VIDEO_PARTS for _, s, _ in vc.iters[-4:])
    states = srv.ROADS.states()
    assert set(states) == {"imgtxt", "video", "browse"} and "halted" not in states.values()
