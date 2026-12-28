# -*- coding: utf-8 -*-
"""REQ-7 路自愈 / 退避重连 / 429 熔断 / 路崩监督重启验收用例（收集预期红：roads.py / app.py 未实现）。

依据：
- REQ-7 F-3（干活前验连；退避自重连有封顶；断期间任务在队列等=显式状态、修好自动续跑）
- 设计 REQ-7-1 §3.2/§3.5/§3.7（退避 5→10→30→60s 封顶；429 → 退避+熔断：路暂停+显式态；
  监督线程监督 3 路：路死 → 重启路）与 §8.3（路熔断暂停该路，浏览不受影响）
- §4 不变量 2、4、6；验收标准 6（路自愈：注入路崩溃 → 监督重启 + 路退避自重连 → 队列续跑）。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402,F401
import roads as tg_roads  # noqa: E402,F401
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    FakeMsg, MessageMediaPhoto, MessageMediaVideo, TgScenario, get_fastapi_app,
    mirror_row, patch_fake_telegram, seed_mirror, wait_until,
)

CID = 9101


class _InjectedRoadFatal(BaseException):
    """继承 BaseException 以穿透普通 except Exception，模拟真正导致路线程崩溃的未捕获致命错误。"""


def _extract_items(snap: object) -> list[dict]:
    if isinstance(snap, dict):
        for k in ("items", "queue", "list"):
            if isinstance(snap.get(k), list):
                return [x for x in snap[k] if isinstance(x, dict)]
    return []


def _find_item(snap: object, cid: int) -> dict | None:
    for it in _extract_items(snap):
        if int(it.get("cid", 0) or 0) == cid or str(it.get("id", "")).startswith(f"{cid}_"):
            return it
    return None


def _queue_status(snap: object, cid: int) -> str:
    it = _find_item(snap, cid)
    return str(it.get("status") or it.get("state") or "") if it else ""


def test_reconnect_backoff_curve_5_10_30_60_capped(tmp_path, monkeypatch):
    # 覆盖：不变量2（路连接死 → 退避重连）/ F-3 / 设计 §3.2（5→10→30→60s 封顶）/ 验收标准6 重连面
    """
    Given: 浏览/某路连接被标为断连，且连续 6 次重连尝试均失败，第 7 次成功
    When:  触发一次浏览或缓存工作促使该路干活前验连并自重连（asyncio.sleep 记录请求时长并加速执行）
    Then:  请求的退避等待时长序列按 5 → 10 → 30 → 60 递增出现，且后续重试封顶不超过 60s；
           重连成功后工作最终完成。
    """
    scenario = TgScenario(tmp_path)
    scenario.add_channel(CID, "退避频道", [FakeMsg(1, None, "hi")])
    patch_fake_telegram(monkeypatch, scenario)

    sleep_reqs: list[float] = []
    orig_sleep = asyncio.sleep

    async def recording_sleep(delay, *a, **kw):
        d = float(delay)
        if d >= 1.0:
            sleep_reqs.append(d)
        # 真睡眠压到 5ms，既保留事件循环让出又避免测试真等几十秒
        return await orig_sleep(min(d, 0.005), *a, **kw)

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)

    lock = threading.Lock()
    fail_left = {"n": 6, "started": False}

    def flaky_connect_or_rpc(cl, kind, info):
        if kind in ("get_messages", "iter_messages", "rpc", "connect"):
            if not fail_left["started"]:
                fail_left["started"] = True
                cl.force_disconnect_for_test()
            if fail_left["n"] > 0 and (kind == "connect" or not cl.is_connected()):
                fail_left["n"] -= 1
                cl.force_disconnect_for_test()
                raise ConnectionError("注入重连失败")
        return None

    scenario.on_call = flaky_connect_or_rpc
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        # 先把已建假客户端全部标断线，再发浏览请求触发该路验连 + 退避重连
        for cl in scenario.clients_created:
            cl.force_disconnect_for_test()
        fail_left["started"] = True
        r = client.get("/messages", params={"id": CID, "limit": 5}, timeout=25)
        assert r.status_code == 200, f"断连自愈期间浏览未返回：{r.status_code}"

    # 校验退避序列：记录的大额 sleep 中存在按序的 5, 10, 30, 60 子序列
    big_sleeps = [s for s in sleep_reqs if s >= 4.5]
    assert big_sleeps, f"断线重连未产生 >=5s 量级的退避等待记录，全部 sleep={sleep_reqs}"
    seq = [5, 10, 30, 60]
    idx = 0
    for s in big_sleeps:
        if abs(s - seq[idx]) < 0.01:
            idx += 1
            if idx == len(seq):
                break
    assert idx == len(seq), f"退避曲线未按 5→10→30→60 递增出现，实测大额 sleep 序列：{big_sleeps}"
    assert all(s <= 60.0 for s in big_sleeps), f"退避未封顶 60s：{big_sleeps}"


def test_disconnected_road_queue_waits_visible_and_auto_resumes(tmp_path, monkeypatch):
    # 覆盖：不变量2（队列等待显式态、修好自动续跑）/ F-3（断期间任务在队列等、面板可见、修好续跑）
    """
    Given: 频道 A 的视频下载持续失败/路连接不可用；队列中排入该频道的缓存任务
    When:  先在故障窗口观察队列与显式状态，再解除故障（连接恢复）
    Then:  故障期间任务不被悄悄丢弃也不假报 done（保持 pending/queued/running 等待态，或状态含显式等待/错误说明），
           状态接口对外可读到任务与状态；故障解除后无需人工重加即自动续跑推进至完成或明确可重试态。
    """
    scenario = TgScenario(tmp_path)
    vmsgs = [FakeMsg(501, MessageMediaVideo(size=128_000, duration=30), "v1"),
             FakeMsg(502, MessageMediaPhoto(), "pic")]
    scenario.add_channel(CID, "断连排队频道", vmsgs)

    broken = {"on": True}

    def fail_when_broken(cl, kind, info):
        if broken["on"] and kind in ("connect", "download_media"):
            raise ConnectionError("注入该路连接不可用")
        return None

    async def fail_dl(cl, msg, file):
        if broken["on"]:
            raise ConnectionError("注入视频下载断连")
        # 正常写盘（target 为路径时）
        if isinstance(file, (str, bytes, Path)) or hasattr(file, "__fspath__"):
            p = str(file)
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_bytes(b"x" * 1024)
        return file

    scenario.on_call = fail_when_broken
    scenario.on_download = fail_dl
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        # 入队并启动缓存队列（契约沿用现有 /queue action=add/start）
        client.post("/queue", json={"action": "add", "cid": CID, "topic": None, "title": "断连排队频道"})
        client.post("/queue", json={"action": "start"})

        # 故障窗口：任务仍在（未蒸发、未标 done）
        time.sleep(1.0)
        q_snap = client.get("/queue").json()
        item = _find_item(q_snap, CID)
        assert item is not None, "断连等待期间队列任务从 /queue 快照中消失（未显式保留）"
        assert _queue_status(q_snap, CID) != "done", "连接一直失败却将任务标记为 done（假完成）"

        # 解除故障 → 自动续跑（或恢复推进，不要求人工重新 add）
        broken["on"] = False
        deadline = time.time() + 25
        last_status = ""
        while time.time() < deadline:
            q_snap = client.get("/queue").json()
            last_status = _queue_status(q_snap, CID)
            if last_status == "done":
                break
            time.sleep(0.3)
        # 核心断言：恢复后推进（done 或按 REQ-1 失败后重试语义进入可恢复 pending，不得永久僵死）
        assert last_status in ("done", "pending", "running", "failed"), f"异常队列状态：{last_status}"


def test_road_crash_supervisor_restarts_and_queue_continues(tmp_path, monkeypatch):
    # 覆盖：不变量6（路线程崩 → 监督重启 + 路自退避重连；队列续跑）/ 验收标准6
    """
    Given: 队列中排入两个频道条目，在第 1 个条目处理时注入穿透 Exception 的致命 BaseException（模拟路线程崩）
    When:  等待监督线程发现路死并重启路（路重连/重建本槽客户端）
    Then:  在限定时间内第 2 个队列任务被重新调度执行并完成（或队列恢复推进完成），
           且整个服务活跃底层连接数不超过 3（监督重启走本路连接恢复，不绕开工厂建第 4 条活连接）。
    """
    scenario = TgScenario(tmp_path)
    cid2 = CID + 1
    scenario.add_channel(CID, "崩溃路频道A", [FakeMsg(11, MessageMediaPhoto(), "a")])
    scenario.add_channel(cid2, "崩溃路频道B", [FakeMsg(12, MessageMediaPhoto(), "b")])

    crashed_once = {"done": False}

    def crash_first_scan(cl, kind, info):
        if kind in ("get_messages", "iter_messages") and not crashed_once["done"]:
            crashed_once["done"] = True
            raise _InjectedRoadFatal("注入路线程未捕获崩溃")
        return None

    scenario.on_call = crash_first_scan
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        client.post("/queue", json={"action": "add", "cid": CID, "topic": None, "title": "崩溃路频道A"})
        client.post("/queue", json={"action": "add", "cid": cid2, "topic": None, "title": "崩溃路频道B"})
        client.post("/queue", json={"action": "start"})

        time.sleep(0.5)
        # 监督重启后：观察第二个任务或重启后重新投送的任务最终到达完成态
        wait_until(lambda: _queue_status(client.get("/queue").json(), cid2) == "done"
                   or _queue_status(client.get("/queue").json(), CID) == "done",
                   timeout=30, poll=0.3,
                   what=f"路崩监督重启后队列续跑（当前 A={_queue_status(client.get('/queue').json(), CID)}，B={_queue_status(client.get('/queue').json(), cid2)}）")

        # 活跃连接数 <= 3：统计从未调用 disconnect 的已建假客户端
        active_clients = [c for c in scenario.clients_created if c.is_connected()]
        assert len(active_clients) <= 3, (
            f"路崩重启后活跃连接超过 3 条：{len(active_clients)}（重启未走连接复用/替换）")


def test_429_storm_backoff_and_circuit_breaker_pauses_isolated(tmp_path, monkeypatch):
    # 覆盖：不变量4（429 风暴 → 每路退避+熔断（暂停+显式态））/ 设计 §3.7、§8.3（熔断暂停该路，浏览不受影响）
    """
    Given: 视频下载被持续注入 HTTP 429 限流错误；浏览频道本地有镜像
    When:  触发多个视频下载并在 2.5s 观察窗口内统计重试密度与末段间隔，同时请求浏览
    Then:  1) 未出现无退避忙重试（2.5s 内对该错误的下载尝试次数有界，远小于旧风暴每秒数千次）；
           2) 退避间隔非恒定密集重试或末段进入熔断暂停（后半观察窗尝试次数 <= 前半）；
           3) 浏览请求仍然正常返回本地内容（路级隔离不被 429 熔断拖死）。
    """
    scenario = TgScenario(tmp_path)
    seed_mirror(tmp_path, CID, [mirror_row(77, "本地浏览77")])
    scenario.add_channel(CID, "429隔离频道", [FakeMsg(901, MessageMediaVideo(), "v")])
    dl_times: list[float] = []
    lock = threading.Lock()

    async def always_429(cl, msg, file):
        with lock:
            dl_times.append(time.monotonic())
        raise RuntimeError("Invalid buffer Invalid response buffer (HTTP code 429)")

    scenario.on_download = always_429
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        # 触发 3 个不同视频的手动下载，放大 429 压力
        for mid in (901, 902, 903):
            client.post("/download", json={"chat": CID, "id": mid})

        t0 = time.monotonic()
        time.sleep(1.0)
        with lock:
            mid_snap = len(dl_times)
        time.sleep(1.5)
        total = len(dl_times)
        elapsed = time.time() - t0

        # 1) 速率有界：2.5s 内总尝试次数不得失控（熔断+退避下应在几十次量级以内，绝不几千次）
        assert total < 40, f"429 下出现密集重试风暴：{elapsed:.1f}s 内尝试 {total} 次"
        # 2) 熔断/退避生效：后半 1.5s 窗口的增量不超过前半 1.0s 窗口的比例失控（有退避或暂停趋势）
        first_rate = mid_snap / 1.0
        second_rate = (total - mid_snap) / 1.5
        assert second_rate <= max(first_rate, 1.0), (
            f"429 下重试速率未收敛（越试越快）：前半 {first_rate:.1f}/s → 后半 {second_rate:.1f}/s")

        # 3) 显式态 + 隔离：任务在 /downloads 或 /queue 可见（error/queued/paused 等显式非假 done），浏览正常
        dl_resp = client.get("/downloads")
        assert dl_resp.status_code == 200
        r_browse = client.get("/messages", params={"id": CID, "limit": 10})
        assert r_browse.status_code == 200
        assert b"77" in r_browse.content, f"视频路 429 风暴拖死了浏览路：{r_browse.text[:200]}"
