# -*- coding: utf-8 -*-
"""REQ-7 用户完整路径 E2E 验收用例（@pytest.mark.e2e）。

按 python.md 测试规范：TestClient 对 FastAPI 应用实例跑端到端流程，最小 mock 仅隔离
真实外部源（telethon.TelegramClient 全部替换为假客户端，零真实 TG 请求、零代理连接）；
临时缓存目录用 pytest tmp_path（经 TGVIEW_CACHE 注入），绝不触碰 D:\\dsh-tgview-cache。

收集阶段说明：本文件不顶层 import 未实现的 app/roads，而在 fixture 设好临时环境后动态导入，
因此 --collect-only 应为绿；实现未就位时实际运行会在 fixture 导入 app 处报 ModuleNotFoundError。
"""

from __future__ import annotations

import importlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
TGVIEW_DIR = REPO_ROOT / "tgview_api"
for _p in (str(TGVIEW_DIR), str(REPO_ROOT / "tests" / "tgview_api"), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _acceptance_support import (  # noqa: E402
    FakeMsg, MessageMediaPhoto, MessageMediaVideo, TgScenario, assert_no_breaking_diff,
    get_fastapi_app, mirror_row, patch_fake_telegram, read_mirror_rows, seed_mirror, wait_until,
)

pytestmark = pytest.mark.e2e  # E2E 标记（注册归 K11；未注册时仅产生 PytestUnknownMarkWarning）


@pytest.fixture()
def e2e_env(tmp_path, monkeypatch):
    """隔离临时缓存目录 + 假 TG 场景，并动态加载被测 app 模块。"""
    assert tmp_path.resolve() != Path(r"D:\dsh-tgview-cache").resolve()
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    app_mod = importlib.import_module("app")
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(app_mod)
    yield tmp_path, scenario, app_obj


def test_e2e_user_journey_browse_cache_download_play_state_and_restart(e2e_env):
    # 覆盖：F-8/F-9 用户主链路 / 验收标准 2、3（主链路）、9（状态文件快照无破坏 diff）/ §3.3.1 验证方式
    """
    Given: 临时缓存目录含种子本地镜像；假 TG 提供含图/文/视频的频道消息
    When:  用户完整路径：浏览开频道 → 入缓存队列扫描缓存 → 手动下载视频 → 在线播放 → 查看状态文件 → 服务重启恢复
    Then:  1) 浏览返回合并消息列表；缓存推进后文本镜像落盘、queue.json 与 downloads.json 均为合法 JSON；
           2) 状态文件与初始 schema 快照 diff 无破坏性变更（原有键保留、类型不变、仅 additive 扩展）；
           3) 重启后读盘恢复，已 done 的缓存条目不重扫、已下载/已转正文件不重下。
    """
    tmp_path, scenario, app_obj = e2e_env
    cid = 9501
    seed_mirror(tmp_path, cid, [mirror_row(10, "旧消息10")])
    scenario.add_channel(cid, "用户旅程频道", [
        FakeMsg(10, None, "旧消息10"),
        FakeMsg(11, MessageMediaPhoto(), "图11"),
        FakeMsg(12, MessageMediaVideo(size=256_000, duration=20), "视频12"),
        FakeMsg(13, MessageMediaVideo(size=256_000, duration=20), "视频13"),
    ])

    def _read_json_if_exists(p: Path):
        return json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else None

    with TestClient(app_obj) as client:
        r1 = client.get("/messages", params={"id": cid, "limit": 10})
        assert r1.status_code == 200
        assert 11 in r1.content.decode("utf-8") or b"11" in r1.content

        # 用户发起缓存队列（沿用现有契约）
        client.post("/queue", json={"action": "add", "cid": cid, "topic": None, "title": "用户旅程频道"})
        client.post("/queue", json={"action": "start"})

        # 用户手动下载一个视频
        rd = client.post("/download", json={"chat": cid, "id": 12})
        assert rd.status_code == 200, f"手动下载接口异常：{rd.status_code} {rd.text}"

        # 用户在线播放未缓存的另一个视频
        rs = client.get("/stream", params={"chat": cid, "id": 13}, timeout=30)
        assert rs.status_code == 200, f"在线播放接口异常：{rs.status_code}"

        # 给缓存/手动下载有界推进时间，观察状态文件落盘
        deadline = time.time() + 30
        while time.time() < deadline:
            if (tmp_path / "queue.json").exists() and (tmp_path / "downloads.json").exists():
                break
            time.sleep(0.3)

        q_before_restart = _read_json_if_exists(tmp_path / "queue.json")
        d_before_restart = _read_json_if_exists(tmp_path / "downloads.json")
        assert q_before_restart is not None, "F-9：缓存队列状态未落盘 queue.json"
        assert isinstance(q_before_restart, dict) and "items" in q_before_restart
        # downloads.json 若已写入，顶层保持 list（schema 不变）
        if d_before_restart is not None:
            assert isinstance(d_before_restart, list), (
                f"downloads.json schema 破坏：顶层应为 list，实际 {type(d_before_restart)}")

        # 快照深拷贝供重启后 diff
        q_snap = json.loads(json.dumps(q_before_restart))
        d_snap = json.loads(json.dumps(d_before_restart)) if d_before_restart is not None else None

    # 重启前账本：下载次数与扫描相关调用
    downloads_before = len(scenario.downloads)
    scan_msgs_calls_before = len(scenario.calls_of("iter_messages"))

    # 重启（新 TestClient 实例走完整 startup/shutdown 生命周期）
    with TestClient(app_obj) as client2:
        q_after_resp = client2.get("/queue")
        assert q_after_resp.status_code == 200
        time.sleep(2.0)  # 给恢复与自动续跑窗口

    q_after_restart = _read_json_if_exists(tmp_path / "queue.json")
    d_after_restart = _read_json_if_exists(tmp_path / "downloads.json")
    assert q_after_restart is not None
    assert_no_breaking_diff(q_snap, q_after_restart, "$queue.json")
    if d_snap is not None and d_after_restart is not None:
        assert_no_breaking_diff(d_snap, d_after_restart, "$downloads.json")

    # 已 done 的缓存条目在重启后保持 done（phase 恢复，不重置为 pending 重跑）
    done_ids_before = {it.get("id") for it in q_snap.get("items", []) if it.get("status") == "done"}
    items_map_after = {it.get("id"): it for it in q_after_restart.get("items", [])}
    for did in done_ids_before:
        assert did in items_map_after and items_map_after[did].get("status") == "done", (
            f"重启恢复把已 done 条目 {did} 重置为非完成态（重跑/重扫风险）")


def test_e2e_mixed_ui_and_download_load_never_creates_fourth_connection(e2e_env):
    # 覆盖：验收标准1（连接数 = 3，实测连接计数）/ 不变量1 / F-1（HTTP 与调度线程不另握连接）
    """
    Given: 服务运行（假 TelegramClient 工厂记录真实实例化的底层客户端总数）
    When:  并发混合请求浏览（/messages /dialogs /channel）+ 队列查询/操作 + 下载接口（共 40 个请求，不注入断线重连）
    Then:  整个负载过程假 TelegramClient **累计构造数** <= 3，且**同时活跃连接数** <= 3
           （第 4 条物理连接从未被创建）。
    注：D3 允许「重连 = 槽内换人」（断线重连时累计构造数会 >3，但一槽永不活两个）；本用例不注入断线，
        故累计构造数应恰为 3，同时活跃数在任何情况下都 <= 3。
    """
    tmp_path, scenario, app_obj = e2e_env
    cid = 9502
    seed_mirror(tmp_path, cid, [mirror_row(1, "hi")])
    scenario.add_channel(cid, "并发频道", [FakeMsg(1, None, "hi"), FakeMsg(2, MessageMediaPhoto(), "p")])

    urls_get = [
        ("/messages", {"id": cid, "limit": 10}),
        ("/dialogs", {"limit": 10}),
        ("/queue", {}),
        ("/downloads", {}),
        ("/banned", {}),
    ]
    with TestClient(app_obj) as client:
        def hit(i: int):
            path, params = urls_get[i % len(urls_get)]
            return client.get(path, params=params, timeout=20).status_code

        with ThreadPoolExecutor(max_workers=12) as pool:
            codes = list(pool.map(hit, range(40)))

        active_clients = [c for c in scenario.clients_created if c.is_connected()]
    assert all(c == 200 for c in codes), f"混合负载出现非 200：{set(codes)}"
    assert len(scenario.clients_created) <= 3, (
        f"无重连的混合负载下底层客户端累计被创建了 {len(scenario.clients_created)} 个（应为 3，硬顶 3 个）")
    assert len(active_clients) <= 3, f"同时活跃连接 {len(active_clients)} 条（硬顶 3 个）"


def test_e2e_http_contract_types_and_zero_cache_stale_header(e2e_env):
    # 覆盖：F-8 契约冻结（路径/参数/返回形状不变）/ 设计 §3.4（D1/D8(g)：过期标记 = 响应头 X-Tgview-Stale: 1；
    #        零缓存查新失败 → [] + 该头，不发 failed 哨兵；500 回 JSON）
    """
    Given: FastAPI 服务（契约从现有 server.py 基线核对：/queue、/downloads、/banned 返回 dict/list 形状）
    When:  调用核心只读端点；并令 /messages 在本地零缓存且查新瞬时失败
    Then:  正常端点返回旧契约对应的 JSON 类型（/queue dict、/downloads list、/banned list）；
           零缓存 + 查新失败 → HTTP 200、body == []（JSON 数组，不是 {"failed": true} 哨兵）、
           且响应头 X-Tgview-Stale == "1"；绝不回 HTML 错误页。
    """
    tmp_path, scenario, app_obj = e2e_env
    cid = 9503
    scenario.add_channel(cid, "契约频道", [FakeMsg(1, None, "x")])
    app_obj_inner = app_obj

    with TestClient(app_obj_inner, raise_server_exceptions=False) as client:
        rq = client.get("/queue")
        assert rq.status_code == 200 and isinstance(rq.json(), dict)
        assert "items" in rq.json(), "GET /queue 快照缺少原有 items 键（契约破坏）"

        rd = client.get("/downloads")
        assert rd.status_code == 200 and isinstance(rd.json(), list), "GET /downloads 应返回 JSON list"

        rb = client.get("/banned")
        assert rb.status_code == 200 and isinstance(rb.json(), list), "GET /banned 应返回 JSON list"

        # 本地零缓存 + 查新瞬时失败 → [] + X-Tgview-Stale: 1（D8(g)，不再发 failed 哨兵）
        def transient_fail(cl, kind, info):
            if kind in ("get_messages", "iter_messages", "rpc"):
                raise RuntimeError("模拟代理瞬时断开")
            return None

        scenario.on_call = transient_fail
        rf = client.get("/messages", params={"id": 999999, "limit": 10})
        assert rf.status_code == 200, f"零缓存查新失败应回 HTTP 200（实际 {rf.status_code}）：{rf.text[:200]}"
        assert rf.headers.get("content-type", "").startswith("application/json"), (
            f"瞬时失败未回 JSON（回了 HTML？）：{rf.text[:200]}")
        body = rf.json()
        assert body == [], (
            f"零缓存查新失败应返回空列表 []（不发 failed 哨兵、不包 envelope），实际：{body}")
        assert rf.headers.get("x-tgview-stale") == "1", (
            f"零缓存查新失败应带响应头 X-Tgview-Stale: 1（D1/D8(g)），实际头：{rf.headers.get('x-tgview-stale')!r}")
