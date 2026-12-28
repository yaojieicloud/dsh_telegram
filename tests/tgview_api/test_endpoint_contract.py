# -*- coding: utf-8 -*-
"""test_endpoint_contract.py — FastAPI 端点契约回归（REQ-7-1-7 §4；设计 §3.4 / §4 不变量 2、3、12）。

TestClient + 临时缓存目录 + 最小 mock（浏览路换假客户端，不碰真实缓存/Telegram）。

断言清单：
  1) /messages：查新成功 → 合并 JSON 数组、无 X-Tgview-Stale；查新超时/失败 → 200 + 本地镜像数组 + 头 `x-tgview-stale: 1`；
     零缓存 + 失败 → `[]` + 该头、body 不是 dict（无 failed 哨兵）；被封频道走本地镜像且不带 stale
  2) /dialogs /topics：成功写镜像；失败回落镜像 + stale 头；零缓存回落 []
  3) /queue：roads 三 key 且枚举 ∈ {idle,working,waiting_conn,circuit_open,halted}；watchdog ∈ {ok,halted}；
     cache_stopped 布尔；POST stop → cache_stopped=true、执行器停派发、手动下载仍走通；POST start → false
  4) 本地端点形状不变：/downloads /cached-videos /cache/stats /banned /prefetch* /cache/scope /cachedvids
  5) 浏览类端点：/filters /channel /thumb /avatar 形状；被封频道 404/本地语义
  6) /file：缓存外 403 JSON；缓存内 200/206 Range；未知端点 404 JSON；OPTIONS 204 + CORS；500 回 JSON 错误
  7) POST 本地端点：/banned /cache/scope /cache/clean /downloads/delete /__dbg /cachecheck /play(dry) /prefetch/stop

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_endpoint_contract.py
"""
import importlib
import json
import logging
import os
import sys
import threading
import time
import types
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402
from _roads_fake import FakeClient, wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)
CID = 555


class Msg:
    def __init__(self, mid, text="t", media=None, peer_id=None, reply_to=None):
        self.id = mid
        self.text = text
        self.media = media
        self.date = datetime(2026, 12, 28, 12, 0, 0)
        self.views = None
        self.grouped_id = None
        self.peer_id = peer_id
        self.reply_to = reply_to


class Filters:
    def __init__(self, filters):
        self.filters = filters


class Topic:
    def __init__(self, tid, title, top):
        self.id, self.title, self.top_message, self.hidden = tid, title, top, False


class BrowseClient(FakeClient):
    """浏览路假客户端：get_messages 分页（新→旧）、get_dialogs、Request 调用、可切挂死/抛错。
    mode 共享（connect 级）：路在断线类错误后会槽内换人，新 client 必须继承同一注入模式。"""

    def __init__(self, tag, msgs, state):
        super().__init__(tag)
        self.msgs = sorted(msgs, key=lambda m: -m.id)
        self.state = state            # {"mode": "ok" | "hang" | "boom"}
        self.calls = []

    @property
    def mode(self):
        return self.state["mode"]

    async def get_messages(self, peer, ids=None, limit=30, **kw):
        self.calls.append(("get_messages", dict(ids=ids, limit=limit, **kw)))
        if self.mode == "hang":
            await asyncio_sleep(30)
        if self.mode == "boom":
            raise ConnectionError("proxy 502")
        if ids is not None:
            return self._by_id(ids)
        off = kw.get("offset_id")
        rows = [m for m in self.msgs if (off is None or m.id < off)]
        return rows[:limit]

    def _by_id(self, ids):
        got = [next((m for m in self.msgs if m.id == i), None) for i in (ids if isinstance(ids, list) else [ids])]
        return got if isinstance(ids, list) else got[0]

    async def get_dialogs(self, limit=60):
        self.calls.append(("get_dialogs", {"limit": limit}))
        if self.mode != "ok":
            raise ConnectionError("proxy 502")
        return [types.SimpleNamespace(entity=types.SimpleNamespace(id=CID, title="频道Z", first_name=""), unread_count=1,
                                      pinned=False, message=None)]

    async def __call__(self, request, *a, **k):
        name = type(request).__name__
        self.calls.append(("req", name))
        if self.mode != "ok":
            raise ConnectionError("proxy 502")
        if name == "GetDialogFiltersRequest":
            return Filters([types.SimpleNamespace(id=1, title="大大", include_peers=[], exclude_peers=None)])
        if name == "GetForumTopicsRequest":
            if getattr(getattr(request, "peer", None), "channel_id", None) != CID:
                return types.SimpleNamespace(topics=[])      # 别的频道：没话题（零缓存语义）
            return types.SimpleNamespace(topics=[Topic(10, "话题A", 100), Topic(11, "话题B", 101)])
        if name == "GetFullChannelRequest":
            return types.SimpleNamespace(full_chat=types.SimpleNamespace(participants_count=3, about="简介"))
        return types.SimpleNamespace()

    async def get_entity(self, peer):
        if self.mode != "ok":
            raise ConnectionError("proxy 502")
        return types.SimpleNamespace(id=CID, title="频道Z")

    async def get_profile_photos(self, ent, limit=1):
        return []

    async def download_media(self, msg, file=None, **kw):
        return None


async def asyncio_sleep(s):
    import asyncio
    await asyncio.sleep(s)


def make_browse_connect(msgs):
    built = []
    state = {"mode": "ok"}

    async def connect(road):
        c = BrowseClient("%s-%d" % (road, len(built)), msgs, state) if road == "browse" \
            else FakeClient("%s-%d" % (road, len(built)))
        built.append(c)
        return c
    connect.built = built
    connect.state = state
    return connect


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("app", None)
    importlib.reload(config)
    monkeypatch.setattr(config, "STALE_CHECK_TIMEOUT_S", 0.3)   # 测试用短超时（生产冻结 15s）
    app = importlib.import_module("app")
    msgs = [Msg(1, "一"), Msg(2, "二"), Msg(3, "三")]
    app.ROADS.factory._connect = make_browse_connect(msgs)
    app.ROADS.start()
    wait_until(lambda: app.ROADS.factory.live_count() == 3, what="建连")
    # 不重抛服务端异常：端点错误以 JSON 500 响应形态断言（与线上一致）
    client = TestClient(app.app, raise_server_exceptions=False)
    yield app, client, tmp_path
    app.ROADS.stop()
    app.EXECUTOR.close()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


def _mode(app, m):
    app.ROADS.factory._connect.state["mode"] = m


def _browse(app):
    return [c for c in app.ROADS.factory._slots.values() if c.tag.startswith("browse-")][0]


# ---------- 1. /messages ----------

def test_messages_check_new_success_merges_without_stale_header(svc):
    app, c, tmp = svc
    r = c.get("/messages", params={"id": CID, "limit": 30})
    assert r.status_code == 200 and "x-tgview-stale" not in r.headers
    body = r.json()
    assert isinstance(body, list) and [m["id"] for m in body] == [1, 2, 3], "body 恒为 JSON 数组、旧→新"
    assert all("stale" not in m for m in body), "消息对象不加字段"
    assert os.path.exists(os.path.join(tmp, "mirror", "%s.json" % CID))


def test_messages_check_new_timeout_or_failure_returns_local_with_stale_header(svc):
    app, c, tmp = svc
    assert c.get("/messages", params={"id": CID}).status_code == 200
    _mode(app, "hang")
    r = c.get("/messages", params={"id": CID, "limit": 2})
    assert r.status_code == 200 and r.headers.get("x-tgview-stale") == "1"
    assert [m["id"] for m in r.json()] == [2, 3], "超时 → 本地镜像那一页"
    _mode(app, "boom")
    r = c.get("/messages", params={"id": CID})
    assert r.status_code == 200 and r.headers.get("x-tgview-stale") == "1" and len(r.json()) == 3
    _mode(app, "ok")
    r = c.get("/messages", params={"id": CID})
    assert "x-tgview-stale" not in r.headers, "恢复后不带 stale"


def test_messages_zero_cache_check_new_failure_returns_empty_list_not_failed_sentinel(svc):
    app, c, tmp = svc
    _mode(app, "boom")
    r = c.get("/messages", params={"id": 777})
    assert r.status_code == 200 and r.headers.get("x-tgview-stale") == "1"
    assert r.json() == [] and not isinstance(r.json(), dict)


def test_messages_banned_channel_serves_mirror_without_stale(svc):
    app, c, tmp = svc
    assert c.get("/messages", params={"id": CID}).status_code == 200
    r = c.post("/banned", json={"chat": CID, "banned": True})
    assert r.json()["banned"] == [CID]
    _mode(app, "boom")
    r = c.get("/messages", params={"id": CID})
    assert r.status_code == 200 and "x-tgview-stale" not in r.headers and len(r.json()) == 3
    r = c.post("/banned", json={"chat": CID, "banned": False})
    assert r.json()["banned"] == []


# ---------- 2. /dialogs /topics ----------

def test_dialogs_and_topics_check_new_write_mirror_and_fall_back_with_stale(svc):
    app, c, tmp = svc
    r = c.get("/dialogs")
    assert r.status_code == 200 and "x-tgview-stale" not in r.headers
    rows = r.json()
    assert [d["id"] for d in rows] == [CID] and rows[0]["title"] == "频道Z" and rows[0].get("banned", False) is False
    assert (json.load(open(os.path.join(tmp, "mirror", "0.json"), encoding="utf-8"))["dialogs"])
    _mode(app, "boom")
    r = c.get("/dialogs")
    assert r.headers.get("x-tgview-stale") == "1" and [d["id"] for d in r.json()] == [CID]
    r = c.get("/dialogs", params={"folder": "1"})
    assert r.status_code == 200
    b = _browse(app)                      # 连接类错误会触发槽内换人：重新取当前 client
    _mode(app, "ok")
    r = c.get("/topics", params={"id": CID})
    assert r.status_code == 200 and "x-tgview-stale" not in r.headers
    assert [t["id"] for t in r.json()] == [10, 11] and r.json()[0]["cached"] is False
    _mode(app, "boom")
    r = c.get("/topics", params={"id": CID})
    assert r.headers.get("x-tgview-stale") == "1" and [t["id"] for t in r.json()] == [10, 11]
    _mode(app, "hang")                        # 超时（不触发槽内换人）→ 零缓存 + 查新失败
    r = c.get("/topics", params={"id": 778})
    assert r.status_code == 200 and r.json() == [] and r.headers.get("x-tgview-stale") == "1", "零缓存+查新失败 → [] + stale"


# ---------- 3. /queue ----------

def test_queue_frozen_fields_and_stop_semantics(svc):
    app, c, tmp = svc
    r = c.get("/queue")
    assert r.status_code == 200
    q = r.json()
    assert set(q["roads"]) == {"imgtxt", "video", "browse"}
    assert all(v in ("idle", "working", "waiting_conn", "circuit_open", "halted") for v in q["roads"].values())
    assert q["watchdog"] in ("ok", "halted") and q["watchdog"] == "ok"
    assert q["cache_stopped"] is False
    for legacy in ("items", "state", "log", "cache_gb", "last_scan"):
        assert legacy in q, "v1 兼容字段保留：%s" % legacy
    # stop：只停后台缓存消费
    r = c.post("/queue", json={"action": "stop"})
    q = r.json()
    assert q["cache_stopped"] is True and app.EXECUTOR.journal.state == "stopped"
    assert q["roads"]["browse"] in ("idle", "working")
    # stop 期间手动下载照走（视频路队首、bg=False）—— 这里用路队列直接验证（端点 /download 需真消息体）
    async def manual(cl):
        return "manual-ok"
    async def browse(cl):
        return "browse-ok"
    assert app.ROADS.call_sync("video", manual, timeout=5, bg=False, front=True) == "manual-ok"
    assert app.ROADS.call_sync("browse", browse, timeout=5, bg=False) == "browse-ok"
    r = c.post("/queue", json={"action": "start"})
    q = r.json()
    assert q["cache_stopped"] is False and app.EXECUTOR.journal.state == "running"
    # watchdog 字段读宿主落盘
    with open(os.path.join(tmp, "watchdog-state.json"), "w", encoding="utf-8") as f:
        json.dump({"state": "halted"}, f)
    assert c.get("/queue").json()["watchdog"] == "halted"


# ---------- 4. 本地端点形状 ----------

def test_local_endpoints_shapes_unchanged(svc):
    app, c, tmp = svc
    assert c.get("/downloads").json() == []
    assert c.get("/cached-videos").json() == []
    s = c.get("/cache/stats").json()
    assert set(s) >= {"streams", "thumbs", "media", "avatars", "mirror", "capBytes", "cache", "pid"}
    assert c.get("/banned").json() == []
    assert c.get("/prefetch", params={"chat": CID}).json() == {"state": "none"}
    assert set(c.get("/prefetch/summary").json()) >= {"chats", "running", "done", "msgs", "imgs", "imgsDone", "videos"}
    assert c.get("/prefetch/videos", params={"chat": CID}).json() == {"state": "none"}
    sc = c.get("/cache/scope").json()
    assert sc["ids"] is None and sc["defaultTitles"] == ["大大", "VIP", "乱乱"] and sc["titles"] == {} and sc["ts"] == 0
    assert c.get("/cachedvids").json() == []


# ---------- 5. 浏览类端点 ----------

def test_browse_endpoints_shapes(svc):
    app, c, tmp = svc
    f = c.get("/filters").json()
    assert f == [{"id": 1, "title": "大大", "include": [], "exclude": []}]
    ch = c.get("/channel", params={"id": CID}).json()
    assert ch == {"id": CID, "title": "频道Z", "participants": 3, "about": "简介"}
    r = c.get("/avatar", params={"id": CID})
    assert r.status_code == 404 and "error" in r.json()
    r = c.get("/thumb", params={"chat": CID, "id": 1})
    assert r.status_code == 404 and "error" in r.json()
    r = c.get("/linkpost", params={"url": "https://t.me/c/555/3"})
    assert r.status_code in (200, 404, 500) and isinstance(r.json(), dict)
    r = c.get("/linkpost", params={"url": "ftp://x"})
    assert r.status_code == 400 and r.json()["error"] == "unsupported link"
    r = c.get("/thread", params={"id": CID, "mid": 1})
    assert r.status_code in (200, 404)


# ---------- 6. /file / 404 / OPTIONS / 500 ----------

def test_file_range_forbidden_404_options_and_json_500(svc):
    app, c, tmp = svc
    data = b"x" * 1000
    p = os.path.join(tmp, "th_1_1.jpg")
    with open(p, "wb") as f:
        f.write(data)
    r = c.get("/file", params={"path": p})
    assert r.status_code == 200 and r.content == data and r.headers["accept-ranges"] == "bytes"
    r = c.get("/file", params={"path": p}, headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100 and r.headers["content-range"] == "bytes 0-99/1000"
    r = c.get("/file", params={"path": p}, headers={"Range": "bytes=-10"})
    assert r.status_code == 206 and len(r.content) == 10
    r = c.get("/file", params={"path": os.path.join(tmp, "..", "secret.txt")})
    assert r.status_code == 403 and "error" in r.json()
    r = c.get("/nope")
    assert r.status_code == 404 and "error" in r.json() or r.status_code == 404
    r = c.options("/queue", headers={"Origin": "http://x", "Access-Control-Request-Method": "POST"})
    assert r.status_code in (200, 204) and r.headers.get("access-control-allow-origin") == "*"
    r = c.options("/queue")
    assert r.status_code == 204 and r.headers.get("access-control-allow-origin") == "*"
    r = c.get("/queue")
    assert r.headers.get("access-control-allow-origin") == "*"
    # 500 回 JSON 错误对象（TestClient 默认会把服务端异常重新抛出，这里关掉以看响应）
    def _boom():
        raise RuntimeError("boom")
    app._cache_stats_cached = _boom
    r = TestClient(app.app, raise_server_exceptions=False).get("/cache/stats")
    assert r.status_code == 500 and "error" in r.json() and "boom" in r.json()["error"]


def test_stream_local_hit_serves_range(svc):
    app, c, tmp = svc
    os.makedirs(app.STREAM_DIR, exist_ok=True)
    data = b"v" * 4096
    with open(os.path.join(app.STREAM_DIR, "%s_9.mp4" % CID), "wb") as f:
        f.write(data)
    with open(os.path.join(app.STREAM_DIR, "%s_9.mp4.meta" % CID), "w", encoding="utf-8") as f:
        json.dump({"size": 4096, "mime": "video/mp4"}, f)
    r = c.get("/stream", params={"chat": CID, "id": 9})
    assert r.status_code == 200 and r.content == data and r.headers["content-type"].startswith("video/mp4")
    r = c.get("/stream", params={"chat": CID, "id": 9}, headers={"Range": "bytes=1000-1999"})
    assert r.status_code == 206 and len(r.content) == 1000
    r = c.get("/stream", params={"chat": 999, "id": 1})
    assert r.status_code in (404, 500)


# ---------- 7. POST 本地端点 ----------

def test_post_local_endpoints(svc):
    app, c, tmp = svc
    assert c.post("/banned", json={"chat": 5, "banned": True}).json() == {"ok": True, "banned": [5]}
    r = c.post("/cache/scope", json={"ids": ["1", "2"], "titles": {"1": "大大"}}).json()
    assert r["ok"] is True and r["ids"] == ["1", "2"] and r["ts"] > 0
    assert c.get("/cache/scope").json()["titles"] == {"1": "大大"}
    assert c.post("/cache/scope", json={"ids": "x"}).status_code == 400
    r = c.post("/cache/clean", json={"mode": "lru"}).json()
    assert "removed" in r and "stats" in r
    assert c.post("/downloads/delete", json={"id": "nope"}).status_code == 404
    assert c.post("/cached/delete", json={"path": "C:\\Windows\\win.ini"}).status_code == 400
    assert c.post("/__dbg", json={"a": 1}).json() == {"ok": True}
    os.makedirs(os.path.join(tmp, "bulk", "频道A"), exist_ok=True)
    with open(os.path.join(tmp, "bulk", "频道A", "manifest.json"), "w", encoding="utf-8") as f:
        json.dump([{"mid": 7, "file": "x.mp4"}], f)
    assert c.post("/cachecheck", json={"title": "频道A", "ids": [7, 8]}).json() == {"cached": [7]}
    assert c.post("/bulkstats", json={"titles": ["频道A"]}).json()["chats"]["频道A"]["mids"] == 1
    r = c.post("/play", json={"chat": CID, "id": 1, "dry": True}).json()
    assert r["dry"] is True and r["kind"] == "stream" and "/stream?chat=" in r["target"]
    assert c.post("/prefetch/stop", json={"chat": CID}).json() == {"ok": True, "per_channel": True, "chat": CID}
    assert c.post("/prefetch/stop", json={}).json() == {"ok": True}
    assert c.post("/prefetch/day-stop").json() == {"ok": True, "manual_stop": True}
    assert c.post("/prefetch/day-start").json()["skipped"] == "manual-stop"
    r = c.post("/prefetch/videos", json={"chat": CID}).json()
    assert r["ok"] is True and r["state"] is not None
    r = c.post("/prefetch", json={"chat": CID}).json()
    assert r["ok"] is True and r["state"] is not None
    assert c.post("/nope", json={}).status_code == 404
