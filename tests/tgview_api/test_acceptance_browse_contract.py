# -*- coding: utf-8 -*-
"""REQ-7 浏览路验收用例（收集预期红：roads.py / app.py 尚未实现）。

依据：REQ-7 F-2（浏览在途=1 严格排队；查 TG 当前页新消息→取回更新镜像→合并本地去重按 ID 排→
返回；查新超时 15s/失败 → 本地 + 过期标记）、F-3（断期间浏览返回本地+过期标记）、
设计 §3.4（D1/D8(g)：过期标记 = 响应头 X-Tgview-Stale: 1，body 恒为 JSON 数组，零缓存查新失败 → [] + 该头、
无 failed 哨兵）、§4 不变量 2、3，验收标准 2。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import roads as tg_roads  # noqa: E402,F401  顶层导入 = 开发未实现时收集预期红
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    FakeMsg, MessageMediaVideo, TgScenario, extract_rows_and_stale,
    get_fastapi_app, mirror_row, patch_fake_telegram, read_mirror_rows, seed_mirror, wait_until,
)

CID = 8801


def _run_browse(client: TestClient, cid: int = CID, limit: int = 30) -> tuple[int, object]:
    """调用冻结契约的 GET /messages?id=&limit= 端点，返回 (状态码, 响应对象)。"""
    r = client.get("/messages", params={"id": cid, "limit": limit})
    return r.status_code, r


def test_browse_concurrent_ui_requests_in_flight_one_fifo(tmp_path, monkeypatch):
    # 覆盖：不变量3 队列推进面 / 验收标准2 前半（浏览在途=1 并发请求串行排队顺序到达）/ F-2
    """
    Given: 浏览路服务运行，假 TG 当前页查询每次耗时 0.12s 并记录并发峰值与开始顺序
    When:  按序标记 6 个并发 UI 请求（携带递增客户端标记偏移量模拟不同翻页请求）
    Then:  假 TG 同一时刻在途查新请求数峰值 == 1（严格不并发）；所有请求均成功返回且不 500；
           浏览查询到达假 TG 的处理顺序与进入浏览路队列顺序一致（严格串行不插队）。
    """
    scenario = TgScenario(tmp_path)
    scenario.add_channel(CID, "浏览频道", [FakeMsg(i + 1, None, f"m{i + 1}") for i in range(30)])

    state_lock = threading.Lock()
    active = 0
    max_active = 0
    start_seq: list[int] = []

    async def query_by_offset(cl, kind, info):
        nonlocal active, max_active
        if kind not in ("get_messages", "iter_messages", "rpc"):
            return None
        req = info.get("request")
        off = int(info.get("offset_id") or getattr(req, "offset_id", 0) or 0)
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        await asyncio.sleep(0.12)
        with state_lock:
            active -= 1
            start_seq.append(off)
        return [FakeMsg(5000 + (off % 50), None, "ok")]

    scenario.on_call = query_by_offset
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    offsets = [100 + i * 10 for i in range(6)]
    with TestClient(app_obj) as client:
        def fire(off):
            r = client.get("/messages", params={"id": CID, "limit": 10, "before_id": off})
            return off, r.status_code, r

        # 小间隔按 offsets 顺序提交，使进入队列顺序确定
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = []
            for off in offsets:
                futs.append(pool.submit(fire, off))
                time.sleep(0.02)
            results = [f.result(timeout=20) for f in futs]

    assert all(sc == 200 for _, sc, _ in results), f"浏览并发请求出现非 200：{[(o, s) for o, s, _ in results]}"
    assert max_active == 1, f"浏览查新在途峰值应为 1，实测 {max_active}"
    # 到达 TG 的顺序与提交顺序一致（在途=1 严格 FIFO 排队，不被并发重排）
    assert start_seq == offsets, f"请求未按到达顺序串行处理：期望 {offsets}，实际 {start_seq}"


def test_browse_fresh_check_merge_dedup_sorted_and_updates_mirror(tmp_path, monkeypatch):
    # 覆盖：F-2 浏览正常路径（查当前页新→取回更新镜像→合并本地去重按 ID 排）/ 验收标准2
    """
    Given: 本地镜像已有消息 id=[10, 12]，TG 当前页有新消息 id=[11, 12]（12 与本地重叠）
    When:  UI 请求 GET /messages?id=CID&limit=10
    Then:  返回合并结果 id 升序 [10, 11, 12]，id=12 不重复；镜像文件被更新（含 11），
           且查新只针对当前页（limit 有界，未触发全量历史遍历）。
    """
    scenario = TgScenario(tmp_path)
    seed_mirror(tmp_path, CID, [mirror_row(10, "本地10"), mirror_row(12, "本地12")])
    scenario.add_channel(CID, "合并频道", [FakeMsg(11, None, "TG新11"), FakeMsg(12, None, "TG新12")])
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        r = client.get("/messages", params={"id": CID, "limit": 10})
        assert r.status_code == 200, r.text
        rows, stale, raw = extract_rows_and_stale(r)
        assert rows is not None, f"正常合并响应应为消息数组（或可提取数组的 additive 结构），实际 {raw}"
        ids = [row["id"] for row in rows]
        assert 11 in ids, f"合并结果未包含 TG 新消息 11：{ids}"
        assert 10 in ids, f"合并结果丢失本地消息 10：{ids}"
        assert ids.count(12) == 1, f"id=12 未去重：{ids}"
        assert ids == sorted(ids), f"返回消息未按 ID 排序：{ids}"

    # 镜像更新落盘检查（文档承诺「更新镜像」）
    mir_rows = read_mirror_rows(tmp_path, CID)
    mir_ids = [m["id"] for m in mir_rows]
    assert 11 in mir_ids, f"查新取回的新消息未更新进本地镜像：{mir_ids}"


def test_browse_check_new_timeout_15s_local_stale_and_queue_continues(tmp_path, monkeypatch):
    # 覆盖：不变量3（查新超时 15s → 本地数组 + 响应头 X-Tgview-Stale: 1；队列继续下一请求）/ 验收标准2 后半 / F-2
    """
    Given: 本地镜像有 id=[10,11]；monkeypatch 捕获查新超时预算并令第 1 次查新超时
    When:  第 1 次请求 /messages，紧接着第 2 次正常请求 /messages
    Then:  第 1 次查新的超时预算 <= 15s；第 1 次响应返回本地消息 10/11 且带响应头 X-Tgview-Stale: 1（HTTP 200）；
           第 2 次请求正常返回新合并结果（不被前一个超时请求卡死，队列继续推进）。
    """
    scenario = TgScenario(tmp_path)
    seed_mirror(tmp_path, CID, [mirror_row(10, "缓存10"), mirror_row(11, "缓存11")])
    scenario.add_channel(CID, "超时频道", [FakeMsg(20, None, "新鲜20")])
    patch_fake_telegram(monkeypatch, scenario)

    captured_timeouts: list[float] = []
    orig_wait_for = asyncio.wait_for
    state = {"timeout_count": 0}

    async def spy_wait_for(aw, timeout=None, *a, **kw):
        # 只观测查新阶段；只要 timeout 在 (5, 30] 秒区间就视作查新预算候选并记录
        if timeout is not None and 5 < float(timeout) <= 30:
            captured_timeouts.append(float(timeout))
            state["timeout_count"] += 1
            if state["timeout_count"] == 1:
                # 关闭内部协程防止 never-awaited 警告，立即模拟超时到达
                if hasattr(aw, "close"):
                    aw.close()
                raise asyncio.TimeoutError("注入查新 15s 超时")
        return await orig_wait_for(aw, timeout, *a, **kw)

    monkeypatch.setattr(asyncio, "wait_for", spy_wait_for)
    # 另提供 on_call 兜底：若实现未用 asyncio.wait_for 而自带计时器，也能在第 1 次查新抛超时
    def fail_first_check(cl, kind, info):
        if kind == "get_messages" and state.get("call_hook_fired") is not True and not captured_timeouts:
            state["call_hook_fired"] = True
            raise asyncio.TimeoutError("注入查新超时（hook 路径）")
        return None

    scenario.on_call = fail_first_check
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        r1 = client.get("/messages", params={"id": CID, "limit": 10}, timeout=20)
        assert r1.status_code == 200, f"查新超时不得回 500：{r1.status_code} {r1.text}"
        rows1, stale1, raw1 = extract_rows_and_stale(r1)
        assert rows1 is not None, f"查新超时须返回本地缓存而非哨兵/空对象：{raw1}"
        ids1 = [row["id"] for row in rows1]
        assert 10 in ids1 and 11 in ids1, f"超时返回未包含本地缓存消息：{ids1}"
        assert stale1 is True, f"查新超时返回本地时缺少响应头 X-Tgview-Stale: 1（D1/D8(g)）：{raw1}"

        # 恢复查新正常：清掉 on_call 注入（后续若仍用 spy_wait_for 已只抛第 1 次）
        scenario.on_call = None
        r2 = client.get("/messages", params={"id": CID, "limit": 10}, timeout=20)
        assert r2.status_code == 200, f"超时后下一请求未恢复（浏览队列卡死）：{r2.status_code}"
        rows2, stale2, raw2 = extract_rows_and_stale(r2)
        assert rows2 is not None, f"下一请求未返回消息列表：{raw2}"
        ids2 = [row["id"] for row in rows2]
        assert 20 in ids2 or 10 in ids2, f"下一请求未正常完成查新合并：{ids2}"

    # 超时预算数值核对（若走 asyncio.wait_for 路径）：必须 <= 15s
    if captured_timeouts:
        assert captured_timeouts[0] <= 15.0, f"查新超时预算超过 15s：{captured_timeouts[0]}"


def test_browse_road_disconnected_serves_local_and_no_fourth_conn(tmp_path, monkeypatch):
    # 覆盖：不变量2 浏览面（路连接死：浏览镜像服务）/ F-3（断的期间浏览返回本地+过期标记）/ §8.3
    """
    Given: 本地镜像有缓存；假 TG 客户端被注入断线（is_connected=False 且查新/重连持续失败）
    When:  连续发起 3 次浏览请求
    Then:  全部返回本地缓存可读（HTTP 200、消息含本地 id，且带响应头 X-Tgview-Stale: 1），不抛 500；
           浏览请求未偷偷新建第 4 条底层客户端连接（clients_created <= 3）。
    """
    scenario = TgScenario(tmp_path)
    seed_mirror(tmp_path, CID, [mirror_row(7, "离线7"), mirror_row(8, "离线8")])
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        # 先把假客户端标为断线并注入查新失败
        def offline(cl, kind, info):
            if kind in ("get_messages", "iter_messages", "rpc"):
                cl.force_disconnect_for_test()
                raise ConnectionError("注入浏览路连接断开")
            return None

        scenario.on_call = offline
        for _ in range(3):
            r = client.get("/messages", params={"id": CID, "limit": 10}, timeout=20)
            assert r.status_code == 200, f"断线期间浏览回 500：{r.text}"
            rows, stale, raw = extract_rows_and_stale(r)
            if rows is not None:
                ids = [row["id"] for row in rows]
                assert 7 in ids and 8 in ids, f"断线时未优先服务本地镜像：{ids}"
                assert stale is True, f"断线查新失败应带响应头 X-Tgview-Stale: 1（D1）：{raw}"
            else:
                # 本地有镜像却未返回数组 = 契约破坏（D8(g)：零缓存+查新失败 → [] + X-Tgview-Stale 头，无哨兵；
                # 有镜像 → 本地镜像数组 + 该头）；本例有本地镜像，必须返回本地
                pytest.fail(f"本地有缓存却在断线时未服务本地镜像，返回：{raw}")

    assert len(scenario.clients_created) <= 3, (
        f"浏览断线重试路径新建了超过 3 条的底层客户端：{len(scenario.clients_created)}")
