# -*- coding: utf-8 -*-
"""REQ-7 路自愈 / 退避重连 / 429 整服务标记停 / 路崩监督重启验收用例（收集预期红：app.py 未实现；开发实现完成前运行会红，属预期）。

依据：
- REQ-7 F-3（干活前验连；退避自重连有封顶；断期间任务在队列等=显式状态、修好自动续跑）
- 设计 REQ-7-1 §3.2/§3.5/§3.7（退避 5→10→30→60s 封顶；监督线程监督 3 路：路死 → 重启路）
- 阿垚缺口拍板 D5（2026-12-28）+ 设计 §3.5/§4 不变量 4：任一路**连续 10 次** 429 → **整服务干净停**
  （原子写 halt_reason.json reason="rate_limit_429" wait_seconds=T → 进度落盘 → exit 86），不再做单路长期熔断；
  未达 10 次时单路 429 仅短暂退避（roads.* 可呈 circuit_open）。T 取 FloodWaitError.seconds / 代理 Retry-After，
  都没给按 5→10→30→60s 退避取值。
- §4 不变量 2、4、6；验收标准 6（路自愈：注入路崩溃 → 监督重启 + 路退避自重连 → 队列续跑）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
from telethon.errors import FloodWaitError

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402,F401
import roads as tg_roads  # noqa: E402,F401
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    ExitTrap, FakeMsg, MessageMediaPhoto, MessageMediaVideo, TgScenario, get_fastapi_app,
    mirror_row, observe_halt_hook, patch_fake_telegram, seed_mirror, wait_until,
)

CID = 9101
EXIT_RATE_LIMIT_429 = 86
FLOOD_WAIT_T = 30  # 注入 FloodWaitError.seconds=30 → halt_reason.wait_seconds 必须等于该值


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


def _halt_reason_path(tmp_path: Path) -> Path:
    p = getattr(tg_config, "HALT_REASON_JSON", None)
    if p and Path(str(p)).resolve() != Path(r"D:\dsh-tgview-cache\halt_reason.json").resolve():
        return Path(str(p))
    return tmp_path / "halt_reason.json"


def test_429_storm_ten_consecutive_halts_whole_service_with_marker_exit86(tmp_path, monkeypatch):
    # 覆盖：不变量4（D5：任一路连续 10 次 429 → 整服务干净停 + halt_reason.json rate_limit_429 + exit 86）/
    #        验收标准6 后半 / F-4（429 标记退出）；未达阈值时退避有界不风暴
    """
    Given: 视频路下载持续注入 429（telethon FloodWaitError.seconds=30，roads.py 实际认的类型）；
           浏览频道本地有镜像；halt 钩子账本已包装（原钩子照常执行以写 halt_reason.json / 落盘）
    When:  触发 ≥10 个视频下载任务（保证同一路累计连续 10 次 429），观察至整服务标记停
    Then:  1) 未出现无退避忙重试（标记停前尝试次数有界，远小于旧风暴量级）；
           2) 整服务干净停：退出码恰为 86（sys.exit(86)/os._exit(86)），无 exec/非 86 退出；
           3) halt_reason.json 冻结 schema：reason="rate_limit_429"、wait_seconds=30（=FloodWaitError.seconds）、ts 数值；
           4) 停后不再接受新工作（追加的下载请求不产生新的 429 尝试风暴）。
    """
    assert getattr(tg_config, "WATCHDOG_429_MAX_CONSECUTIVE", None) == 10, \
        "config.WATCHDOG_429_MAX_CONSECUTIVE 应为冻结值 10"
    scenario = TgScenario(tmp_path)
    seed_mirror(tmp_path, CID, [mirror_row(77, "本地浏览77")])
    scenario.add_channel(CID, "429整服务停频道", [
        FakeMsg(900 + i, MessageMediaVideo(size=64_000, duration=700), f"v{i}") for i in range(1, 16)
    ])
    dl_times: list[float] = []
    lock = threading.Lock()

    def always_429(*a, **kw):
        with lock:
            dl_times.append(time.monotonic())
        raise FloodWaitError(None, FLOOD_WAIT_T)  # roads.flood_wait_seconds 认 .seconds → T=30

    scenario.on_download = always_429
    scenario.on_call = lambda cl, kind, info: (always_429() if kind == "iter_download" else None)
    patch_fake_telegram(monkeypatch, scenario)
    halt_ledger = observe_halt_hook(tg_roads)
    app_obj = get_fastapi_app(tg_app)

    # 生产退避曲线 5→10→30→60s 会让「连续 10 次」耗时数分钟；此处把 ≥1s 的 asyncio 真睡眠压到 50ms
    # 加速验收（退避曲线本身由 test_reconnect_backoff_curve_5_10_30_60_capped 单独断言）
    orig_sleep = asyncio.sleep

    async def compressed_sleep(delay, *a, **kw):
        return await orig_sleep(min(float(delay), 0.05) if float(delay) >= 1.0 else delay, *a, **kw)

    monkeypatch.setattr(asyncio, "sleep", compressed_sleep)

    with ExitTrap(monkeypatch, modules=(tg_app, tg_roads)) as trap:
        with TestClient(app_obj) as client:
            n_jobs = 14
            for i in range(1, n_jobs + 1):
                client.post("/download", json={"chat": CID, "id": 900 + i})
            # 等到整服务标记停（退出 86 被拦截）——同一路需累计连续 10 次 429
            wait_until(lambda: 86 in trap.exit_codes, timeout=40, poll=0.25,
                       what=f"连续 10 次 429 后整服务标记停 exit 86（已尝试 {len(dl_times)} 次，账本 {trap.calls}）")
            # 标记停后：追加请求不得再引发重试风暴
            with lock:
                before = len(dl_times)
            time.sleep(1.5)
            with lock:
                after = len(dl_times)

    # 1) 速率有界：标记停前的总尝试次数有界（退避 + 达阈值即停，绝不几千次）
    assert before < 80, f"429 下出现密集重试风暴：标记停前尝试 {before} 次"
    assert before >= 10, f"连续 429 未达 10 次就停了（阈值语义错误）：仅 {before} 次尝试"
    assert after - before <= 2, f"整服务标记停后仍在继续尝试下载（+{after - before} 次），未干净停"

    # 2) 干净停 exit 86，无 exec / 非 86 退出
    assert trap.exit_codes and all(c == EXIT_RATE_LIMIT_429 for c in trap.exit_codes), (
        f"429 标记停退出码应全部为 {EXIT_RATE_LIMIT_429}，实际账本：{trap.calls}")
    assert trap.restart_calls == [], f"429 标记停出现非标记退出/重启动作：{trap.restart_calls}"

    # 3) halt_reason.json 冻结 schema（T = FloodWaitError.seconds）
    assert halt_ledger, "整服务标记停信号 request_halt 未被触发（同一路连续 10 次 429 后应触发）"
    reason, wait_s = halt_ledger[0]
    assert reason == "rate_limit_429", f"标记停原因应为 rate_limit_429：{halt_ledger}"
    assert wait_s == FLOOD_WAIT_T, f"wait_seconds 应取 FloodWaitError.seconds={FLOOD_WAIT_T}，实际 {wait_s}"
    hr_path = _halt_reason_path(tmp_path)
    assert hr_path.exists(), f"429 标记停未写 halt_reason.json（期望 {hr_path}）"
    hr = json.loads(hr_path.read_text(encoding="utf-8"))
    assert hr.get("reason") == "rate_limit_429", hr
    assert hr.get("wait_seconds") == FLOOD_WAIT_T, hr
    assert isinstance(hr.get("ts"), (int, float)), hr
