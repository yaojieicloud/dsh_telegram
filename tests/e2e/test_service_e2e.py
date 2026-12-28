# -*- coding: utf-8 -*-
"""test_service_e2e.py — 真实服务全流程 E2E（REQ-7-1-11 §4；@pytest.mark.e2e）。

真实 `tgview_api/server.py` 子进程（uvicorn + 三路栈 + 执行器 + 内存守护 + 轮转日志），临时缓存目录、
临时端口、假 Telegram 世界（_fake_tg）。不碰真实缓存、不碰真实会话。

场景（浏览 → 缓存 → 下载 → 播放 → kill -9 恢复 → stop/start → 看门狗标记文件）：
  1) 浏览：/dialogs /messages /topics 经浏览路查新成功，无 stale 头；镜像落盘
  2) 缓存：/queue add + start → 图片文本路扫描逐页落盘 + 图片下载，视频登记进视频路下载 → 条目 done（含 topics 相）
  3) 手动下载 /download → 视频路队首 → done + 文件落盘；/stream 本地命中 200
  4) kill -9 → 重启 → /queue 状态恢复（不重扫：done 条目只做有界增量查新、不全量重走分页、不重下）、server.pid 纯整数、轮转日志存在
  5) /queue stop → cache_stopped=true + 执行器停派发；手动下载仍完成；start 恢复
  6) soak 正式口径（2 频道全排水 + topics）经 soak_harness 判定 PASS（commit 容差 / 断连 / 零 429）

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest -m e2e tests/e2e/test_service_e2e.py
"""
import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))

pytestmark = pytest.mark.e2e


def _wait(cond, timeout=120, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.5)
    raise AssertionError("timeout %ss waiting: %s" % (timeout, what))


def test_e2e_browse_cache_download_play_kill_restart_and_stop(tg_service):
    svc = tg_service
    assert svc.pid_file() and str(svc.pid_file()).isdigit(), "server.pid 纯整数"

    # 1) 浏览
    st, rows, h = svc.get("/dialogs")
    assert st == 200 and [r["id"] for r in rows] == [9001, 9002] and "X-Tgview-Stale" not in h
    st, msgs, h = svc.get("/messages?id=9001&limit=20")
    assert st == 200 and len(msgs) == 20 and "X-Tgview-Stale" not in h
    st, topics, h = svc.get("/topics?id=9002")
    assert st == 200 and [t["id"] for t in topics] == [201, 202]
    assert os.path.exists(os.path.join(svc.cache, "mirror", "9001.json"))

    # 2) 缓存：2 频道入队 → start → 全部 done（scan→drain→topics）
    st, q = svc.post("/queue", {"action": "add", "cid": 9001, "topic": None, "title": "大大"})
    assert st == 200 and len(q["items"]) == 1
    st, q = svc.post("/queue", {"action": "add", "cid": 9002, "topic": None, "title": "VIP"})
    st, q = svc.post("/queue", {"action": "start"})
    assert q["cache_stopped"] is False and q["roads"].keys() == {"imgtxt", "video", "browse"}

    def all_done():
        _s, qq, _h = svc.get("/queue")
        return qq if all(i["status"] == "done" and i["phase"] == "done" for i in qq["items"]) else None
    q = _wait(all_done, 240, "两频道全排水 + topics 相完成")
    prog = {i["cid"]: i["progress"] for i in q["items"]}
    for cid in (9001, 9002):
        assert prog[cid]["heads"]["main"] and prog[cid]["topics_done_ids"], "主消息流 + 话题都完成"
        assert prog[cid]["errors"] == 0
    # 图片经图片文本路、视频经视频路下载（假世界记录了每路 RPC）
    roads_dl = {c["road"] for c in svc.calls("download_media")}
    assert roads_dl == {"imgtxt", "video"}, roads_dl
    bulk = os.path.join(svc.cache, "bulk")
    files = sum(len(fns) for _d, _n, fns in os.walk(bulk))
    assert files > 50, "媒体 + posts.md 已落盘：%d" % files

    # 3) 手动下载（视频路队首）+ 播放本地命中
    st, r = svc.post("/download", {"chat": 9001, "id": 1010})
    assert st == 200 and r["task"]["status"] in ("queued", "downloading", "done")
    _wait(lambda: svc.get("/downloads")[1] and [t for t in svc.get("/downloads")[1] if t["id"] == "9001_1010"][0]["status"] == "done",
          60, "手动下载完成")
    st, body, h = svc.get_raw("/stream?chat=9001&id=1010")
    assert st == 200 and isinstance(body, (bytes, bytearray)) and len(body) > 0, "本地命中直接服务"

    # 4) kill -9 → 重启 → 状态恢复、不重扫
    commit0 = svc.commit_bytes()
    assert commit0 > 0
    gm_before = len(svc.calls("get_messages"))
    dl_before = len(svc.calls("download_media"))
    svc.kill9()
    svc.start()
    _s, q2, _h = svc.get("/queue")
    assert all(i["status"] == "done" for i in q2["items"]), "状态文件恢复"
    assert os.path.exists(os.path.join(svc.cache, "server.log")), "Python 自管轮转日志"
    time.sleep(3)
    # 不重扫 = 不全量重走分页 + 不重下：done 条目重启只做有界增量查新（每频道 ≤1 次 get_messages；
    # 全量重扫会是 分页×频道 ≈4+ 次），已落盘的存在即跳过（download_media 不增长）。
    gm_after = len(svc.calls("get_messages"))
    dl_after = len(svc.calls("download_media"))
    assert dl_after == dl_before, "重启后不重下（download_media %d→%d）" % (dl_before, dl_after)
    assert gm_after - gm_before <= 2, "重启后不重扫（done 条目有界增量查新，get_messages 实增 %d）" % (gm_after - gm_before)

    # 5) stop / start 语义
    st, q = svc.post("/queue", {"action": "stop"})
    assert q["cache_stopped"] is True and q["state"] == "stopped"
    st, r = svc.post("/download", {"chat": 9002, "id": 1010})
    _wait(lambda: [t for t in svc.get("/downloads")[1] if t["id"] == "9002_1010"][0]["status"] == "done", 60,
          "stop 期间手动下载照走")
    st, q = svc.post("/queue", {"action": "start"})
    assert q["cache_stopped"] is False and q["state"] == "running"
    assert q["watchdog"] in ("ok", "halted")


def test_e2e_soak_release_profile_two_channels_full_drain_topics_commit_flat(tg_service):
    import soak_harness
    rep = soak_harness.run_soak(tg_service, channels=(9001, 9002), sample_s=1.0, max_seconds=300, since_ts=time.time())
    assert rep["done"], rep
    assert rep["commit_ok"], "commit 尾窗均值 ≤ 首窗均值 + 256MB 且不单调增长：%s" % rep
    assert rep["reconnects_ok"] and rep["zero_429_storm"], rep
    assert rep["c5_video_cache"]["files"] > 0 and rep["c5_video_cache"]["mb_per_s"] is not None, rep["c5_video_cache"]
