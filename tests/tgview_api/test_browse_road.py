# -*- coding: utf-8 -*-
"""test_browse_road.py — 浏览路单元+Mock（REQ-7-1-3 §4；设计 §4 不变量 2、3、12）。

断言清单：
  1) 查新成功：合并去重、按 id 升序、新行缺引用时保留旧引用、镜像写回、stale=False；幂等
  2) 查新超时（STALE_CHECK_TIMEOUT_S，测试调短）→ 返回本地镜像那一页 + stale=True；队列继续（下一请求成功）
  3) 查新抛异常 / 浏览路不可用 → 本地镜像 + stale=True
  4) 本地零缓存 + 查新失败 → 空列表 [] + stale=True，结果里没有任何 failed 哨兵对象
  5) 在途=1：并发 /messages 请求经浏览路严格串行（同一时刻最多 1 个查新在跑）
  6) /queue stop（cache_stopped=true）不暂停浏览路
  7) select_page / merge_message_rows 纯函数边界

本任务只测 roads.py 内部 stale 标志；响应头 X-Tgview-Stale: 1 的映射归 K7。

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_browse_road.py
"""
import asyncio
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
from roads import RoadManager, BrowseResult, merge_message_rows, select_page  # noqa: E402
from _roads_fake import make_connect, wait_until  # noqa: E402

logging.getLogger("tgview.roads").setLevel(logging.CRITICAL)


class Msg:
    def __init__(self, mid, text="t", reply=None):
        self.id = mid
        self.text = text
        self.reply = reply


def row_of(m, q=None):
    r = {"id": m.id, "text": m.text, "quote": None}
    if q is not None:
        r["quote"] = {"mid": q.id, "text": q.text}
    return r


class Mirror:
    """内存镜像（dict 深拷贝，模拟读盘写盘）。"""

    def __init__(self, cid_rows=None):
        self.data = {cid: {"msgs": {"all": list(rows)}} for cid, rows in (cid_rows or {}).items()}
        self.saves = 0

    def load(self, cid):
        import copy
        return copy.deepcopy(self.data.get(cid, {}))

    def save(self, cid, obj):
        import copy
        self.data[cid] = copy.deepcopy(obj)
        self.saves += 1


@pytest.fixture
def mgr():
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    m.start()
    wait_until(lambda: m.factory.live_count() == 3, what="建连")
    yield m
    m.stop()


def _fetch(pages):
    """fetch_new(client) 工厂：按调用顺序返回 pages（msg 列表或 (msgs, quotes)）；记录在途数。"""
    state = {"i": 0, "inflight": 0, "max": 0, "calls": 0}
    pages = list(pages)

    async def fetch(client):
        state["calls"] += 1
        state["inflight"] += 1
        state["max"] = max(state["max"], state["inflight"])
        try:
            await asyncio.sleep(0.15)
            page = pages[min(state["i"], len(pages) - 1)]
            state["i"] += 1
            return page
        finally:
            state["inflight"] -= 1
    fetch.state = state
    return fetch


# ---------- 1. 成功合并 ----------

def test_check_new_success_merges_dedup_sorted_keeps_quote_and_writes_mirror(mgr):
    mir = Mirror({7: [{"id": 1, "text": "old", "quote": None},
                      {"id": 2, "text": "old2", "quote": {"mid": 9, "text": "q"}}]})
    fetch = _fetch([([Msg(2, "new2"), Msg(3, "new3"), Msg(4, "new4")], [None, None, Msg(40, "qq")])])
    res = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=fetch, row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert isinstance(res, BrowseResult) and res.stale is False
    assert [r["id"] for r in res.rows] == [1, 2, 3, 4], "按 id 升序、去重"
    assert res.rows[0]["text"] == "old" and res.rows[0]["quote"] is None
    assert res.rows[1]["text"] == "new2" and res.rows[1]["quote"]["text"] == "q", "新行缺引用保留旧引用"
    assert res.rows[3]["quote"] == {"mid": 40, "text": "qq"}
    assert mir.saves == 1 and [r["id"] for r in mir.data[7]["msgs"]["all"]] == [1, 2, 3, 4]
    rows, stale = res
    assert stale is False and len(rows) == 4


def test_check_new_idempotent_and_quotes_tuple_form(mgr):
    mir = Mirror()
    page = ([Msg(5), Msg(6)], [None, Msg(60, "quoted")])
    fetch = _fetch([page])
    kw = dict(fetch_new=fetch, row_of=row_of, mirror_load=mir.load, mirror_save=mir.save)
    r1 = roads.browse_messages(mgr, 1, "all", limit=30, **kw)
    r2 = roads.browse_messages(mgr, 1, "all", limit=30, **kw)
    assert r1.rows == r2.rows and r2.stale is False
    assert r2.rows[1]["quote"] == {"mid": 60, "text": "quoted"}
    assert len(mir.data[1]["msgs"]["all"]) == 2


# ---------- 2/3. 超时与失败回落 ----------

def test_check_new_timeout_returns_local_page_stale_and_queue_continues(mgr, monkeypatch):
    monkeypatch.setattr(config, "STALE_CHECK_TIMEOUT_S", 0.2)
    local = [{"id": i, "text": "L%d" % i, "quote": None} for i in range(1, 41)]
    mir = Mirror({7: local})

    async def hang(client):
        await asyncio.sleep(30)

    async def ok(client):
        return [Msg(100, "fresh")]

    pages = {"fn": hang}

    async def fetch(client):
        return await pages["fn"](client)

    t0 = time.time()
    res = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=fetch, row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert time.time() - t0 < 3, "查新须在超时后立即回落"
    assert res.stale is True and res.rows == local[-30:], "超时 → 本地镜像那一页 + stale"
    assert mir.saves == 0, "查新失败不写镜像"
    # 队列继续：下一请求不被卡死
    pages["fn"] = ok
    res2 = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=fetch, row_of=row_of,
                                 mirror_load=mir.load, mirror_save=mir.save)
    assert res2.stale is False and res2.rows[-1]["id"] == 100 and len(res2.rows) == 30, "limit=30 截最新 30 条"


def test_check_new_exception_returns_local_with_stale(mgr):
    local = [{"id": 3, "text": "x", "quote": None}]
    mir = Mirror({7: local})

    async def boom(client):
        raise ConnectionError("proxy 502")

    res = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=boom, row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert res.stale is True and res.rows == local


def test_browse_road_unavailable_returns_local_with_stale():
    # 路未启动（无连接）：call_sync 抛错 → 回落本地
    connect, built = make_connect()
    m = RoadManager(factory=roads.ConnectionFactory(connect_fn=connect))
    mir = Mirror({7: [{"id": 1, "text": "a", "quote": None}]})
    m.roads["browse"].start()
    m.roads["browse"].stop(0)       # 立刻停：无连接
    res = roads.browse_messages(m, 7, "all", limit=30, fetch_new=_fetch([[Msg(2)]]), row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert res.stale is True and res.rows[0]["id"] == 1


# ---------- 4. 零缓存 + 查新失败 ----------

def test_zero_cache_check_new_failure_returns_empty_list_with_stale_no_failed_sentinel(mgr):
    mir = Mirror()

    async def boom(client):
        raise ConnectionError("down")

    res = roads.browse_messages(mgr, 99, "all", limit=30, fetch_new=boom, row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert res.rows == [] and res.stale is True
    assert not isinstance(res.rows, dict) and "failed" not in str(res.rows), "不发 failed 哨兵对象"


def test_zero_cache_check_new_success_returns_fresh_rows(mgr):
    mir = Mirror()
    res = roads.browse_messages(mgr, 99, "all", limit=30, fetch_new=_fetch([[Msg(1), Msg(2)]]),
                                row_of=row_of, mirror_load=mir.load, mirror_save=mir.save)
    assert res.stale is False and [r["id"] for r in res.rows] == [1, 2]
    assert [r["id"] for r in mir.data[99]["msgs"]["all"]] == [1, 2]


# ---------- 5. 在途 = 1 ----------

def test_browse_inflight_one_concurrent_message_requests_serialize(mgr):
    mir = Mirror()
    fetch = _fetch([[Msg(1)], [Msg(2)], [Msg(3)], [Msg(4)]])
    results = [None] * 4

    def run(i):
        results[i] = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=fetch, row_of=row_of,
                                           mirror_load=mir.load, mirror_save=mir.save)

    ths = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(10)
    assert all(r is not None for r in results)
    assert fetch.state["max"] == 1, "同一时刻最多 1 个查新在跑"
    assert fetch.state["calls"] == 4


# ---------- 6. stop 不影响浏览 ----------

def test_queue_stop_does_not_pause_browse_road(mgr):
    mgr.set_cache_stopped(True)
    mir = Mirror()
    res = roads.browse_messages(mgr, 7, "all", limit=30, fetch_new=_fetch([[Msg(1)]]), row_of=row_of,
                                mirror_load=mir.load, mirror_save=mir.save)
    assert res.stale is False and res.rows[0]["id"] == 1
    assert mgr.states()["browse"] in ("idle", "working")


# ---------- 7. 纯函数 ----------

def test_select_page_and_merge_pure_functions():
    rows = [{"id": i, "text": str(i), "quote": None} for i in (1, 2, 3, 4, 5)]
    assert [r["id"] for r in select_page(rows, 2)] == [4, 5]
    assert [r["id"] for r in select_page(rows, 2, before=4)] == [2, 3]
    assert select_page([], 30) == []
    assert select_page(rows, 0) == rows
    merged = merge_message_rows([{"id": 2, "text": "a", "quote": None}], [{"id": 1, "text": "b", "quote": None}])
    assert [r["id"] for r in merged] == [1, 2]
    big = [{"id": i, "text": "", "quote": None} for i in range(10)]
    assert len(merge_message_rows([], big, cap=4)) == 4 and merge_message_rows([], big, cap=4)[0]["id"] == 6
    assert merge_message_rows(None, None) == []
