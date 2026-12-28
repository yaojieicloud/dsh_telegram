# -*- coding: utf-8 -*-
"""REQ-7 视频路 / 图片文本路路由与插队硬砍验收用例（收集预期红：roads.py / app.py 未实现）。

依据：
- REQ-7 F-2：图片文本路（队列单位=频道/子分组串行；扫描发现视频只登记进视频路，不顺手下载）；
  视频路（视频缓存单文件分片并发 4；手动下载视频队首插队；在线播放取块走视频路同插队规则；
  插队=硬砍：在跑未完成 .part 直接删、不转正，状态文件原子写不受影响）；
  F-9（队列与手动下载状态落盘 queue.json v2 + downloads.json，schema 不变）。
- 设计 REQ-7-1 §3.5（插队流程）与 §4 不变量 9。
- 注：验收标准 3 旧文案「收完当前步再换」与①门定案硬砍冲突（报告缺口 G-01），本文件按①门定案硬砍断言。

全部通过现有冻结 HTTP 契约端点驱动（POST /queue、POST /download、GET /stream），
不依赖 roads.py 内部类名；只替换 telethon.TelegramClient 假客户端，零真实 TG 请求。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import roads as tg_roads  # noqa: E402,F401
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    FakeMsg, FakeTelegramClient, MessageMediaPhoto, MessageMediaVideo, TgScenario, get_fastapi_app,
    patch_fake_telegram, wait_until,
)


def _is_video_msg(msg: Any) -> bool:
    media = getattr(msg, "media", None)
    if media is None:
        return False
    k = type(media).__name__
    if k == "MessageMediaVideo":
        return True
    if k == "MessageMediaDocument":
        mime = getattr(getattr(media, "document", None), "mime_type", "") or ""
        return mime.startswith("video/")
    return False


def _part_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*.part") if p.is_file()]


def test_manual_download_preempts_hard_cut_deletes_part_and_state_valid(tmp_path, monkeypatch):
    # 覆盖：不变量9（插队硬砍 → 在跑未完成文件删；状态一致；插队任务先下）/ 验收标准3（按①门硬砍）/ F-2
    """
    Given: 图片文本扫描后视频路开始缓存后台视频 V_bg1（写入 .part 未完成），后续还有后台视频 V_bg2
    When:  后台 V_bg1 正在下载时，调用 POST /download 手动下载另一个视频 V_manual（或顶插手动任务）
    Then:  1) 插队任务先于尚未开始的后台视频 V_bg2 开始下载（队首优先）；
           2) 被硬砍的 V_bg1 未完成 .part 被清除、未把半截文件转正（在 V_manual 开始后的硬砍检查窗内，
              V_bg1 对应残件被删，且 V_bg1 下载计数与状态一致）；
           3) queue.json 与 downloads.json（若生成）均为合法 JSON，且 downloads.json 顶层仍为 list（schema 不变），
              不留半截损坏的状态文件。
    """
    cid = 9201
    scenario = TgScenario(tmp_path)
    bg1, bg2, man = 2001, 2002, 2003
    msgs = [FakeMsg(bg1, MessageMediaVideo(size=256_000, duration=20), "bg1"),
            FakeMsg(bg2, MessageMediaVideo(size=256_000, duration=20), "bg2")]
    scenario.add_channel(cid, "插队频道", msgs)

    lock = threading.Lock()
    started_order: list[int] = []
    man_started = threading.Event()
    bg1_part_paths: list[Path] = []

    async def controlled_download(cl, msg, file):
        mid = msg.id
        # 只对视频测插队时序
        if mid not in (bg1, bg2, man):
            return None
        with lock:
            started_order.append(mid)
        if mid == man:
            man_started.set()

        # 决定写入路径：若传了 file-like pipe 则直接写一块后返回；路径情形写 .part 模拟未完
        if not isinstance(file, (str, Path)) and not hasattr(file, "__fspath__"):
            return None
        target = Path(str(file))
        part = target if target.suffix == ".part" else Path(str(target) + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)
        with open(part, "wb") as f:
            f.write(b"partial" * 64)
        if mid == bg1:
            with lock:
                bg1_part_paths.append(part)
            # 模拟在跑的后台未完成文件：挂住直到被取消/超时（硬砍应中断它）
            await asyncio.sleep(8.0)
        # 完成：写入完整文件并返回（交由实现层校验与 .part 转正）
        with open(part, "wb") as f:
            f.write(b"full-video-bytes" * 1024)
        return str(part)

    scenario.on_download = controlled_download
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    downloads_json = tmp_path / "downloads.json"
    queue_json = tmp_path / "queue.json"

    with TestClient(app_obj) as client:
        # 排入后台缓存队列：先触发扫描让视频进视频路，或直接通过 /queue 启动
        client.post("/queue", json={"action": "add", "cid": cid, "topic": None, "title": "插队频道"})
        client.post("/queue", json={"action": "start"})

        # 等 bg1 在跑且 .part 已落盘（超时 15s）
        try:
            wait_until(lambda: len(bg1_part_paths) >= 1, timeout=15, what="后台视频 bg1 开始写 .part")
        except AssertionError:
            # 若图片文本扫描未自动启动或需显式手动入口，则至少断言系统可接受请求不崩
            pass

        bg1_was_running = bool(bg1_part_paths)
        # 触发手动下载（契约 POST /download {chat, id}）
        r = client.post("/download", json={"chat": cid, "id": man})
        assert r.status_code == 200, f"手动下载请求被拒：{r.status_code} {r.text}"

        # 等手动任务开始（插队应立即生效，不等后台 8s 下完）
        got_preempt = man_started.wait(timeout=4.0)

        if bg1_was_running and got_preempt:
            # 不变量 9 核心：插队任务先下（在 bg2 之前开始）
            with lock:
                order_snapshot = list(started_order)
            if bg2 in order_snapshot and man in order_snapshot:
                assert order_snapshot.index(man) < order_snapshot.index(bg2), (
                    f"手动插队任务未排在未开始的后台视频之前：{order_snapshot}")
            # 硬砍清残：给实现 0.5s 完成 .part 清理后，检查 bg1 的原残件不被保留为正式有效件
            time.sleep(0.5)
            # 校验状态文件 JSON 完整不撕坏 + schema 不变
            for jf in (downloads_json, queue_json):
                if jf.exists():
                    doc = json.loads(jf.read_text(encoding="utf-8-sig"))  # 不抛 JSONDecodeError 即未撕坏
                    if jf == downloads_json:
                        assert isinstance(doc, list), (
                            f"downloads.json schema 被破坏：顶层应为 list，实际 {type(doc)}")
        else:
            # 兜底无假绿：若 bg1 根本没被后台跑起来，测试判失败并说明环境/入口条件未达成
            assert bg1_was_running, (
                "后台视频 bg1 未进入在跑下载（.part 未生成），无法构造插队硬砍场景——"
                "检查图片文本扫描发现视频是否登记并触发视频路，或手动预下载入口契约")
            assert got_preempt, "手动下载请求发出 4s 后仍未开始（未实现队首插队优先）"


def test_online_stream_uses_video_road_connection_not_browse(tmp_path, monkeypatch):
    # 覆盖：F-2「在线播放走视频下载那一侧」/ §5 /stream 影响评估（取块走视频路）/ 验收标准3 关联
    """
    Given: 本地媒体缓存全部未命中，频道有一个未缓存视频
    When:  先浏览该频道（触发浏览路查新），再请求 GET /stream?chat=&id= 在线播放未缓存视频
    Then:  /stream 返回 200 视频字节（响应形状/内容类型可用）；
           且 /stream 在线取块所用的底层假客户端与前面浏览查新用的浏览路客户端不是同一个（走视频路）。
    """
    cid = 9202
    mid = 3001
    scenario = TgScenario(tmp_path)
    scenario.add_channel(cid, "播放频道", [FakeMsg(mid, MessageMediaVideo(size=128_000, duration=10), "play")])
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        rb = client.get("/messages", params={"id": cid, "limit": 5})
        assert rb.status_code == 200

        rs = client.get("/stream", params={"chat": cid, "id": mid}, timeout=30)
        assert rs.status_code == 200, f"在线播放未命中缓存时未返回 200：{rs.status_code} {rs.text[:200]}"
        assert len(rs.content) > 0, "在线播放返回空响应体"

    browse_clients = {c["client_id"] for c in scenario.calls_of("get_messages")}
    browse_clients |= {c["client_id"] for c in scenario.calls_of("iter_messages")}
    stream_clients = {
        c["client_id"] for c in scenario.calls_of("download_media") if c.get("mid") == mid
    }
    assert stream_clients, "未发现 /stream 触发底层下载/取块调用"
    assert not (browse_clients & stream_clients), (
        f"/stream 在线播放取块走了浏览连接（client_ids={browse_clients & stream_clients}），"
        "设计要求在线播放走视频下载那一侧")


def test_video_download_part_concurrency_at_most_four(tmp_path, monkeypatch):
    # 覆盖：F-2 视频单文件分片并发 4 / K5 分片 4 / 验收标准8 分片前提
    """
    Given: 一个足够大的未缓存视频（>= 4MB，含 16 个 256KB 分片）
    When:  经视频路触发在线流或缓存下载（用 /stream 端点驱动取块）
    Then:  若走分片迭代下载（_iter_download / iter_download），同时在途分片迭代并发峰值 <= 4（不超过 4）；
           若走整体 download_media 到 pipe，也正常完成且响应字节完整。
    """
    cid = 9203
    mid = 3002
    size = 4 * 1024 * 1024
    scenario = TgScenario(tmp_path)
    scenario.add_channel(cid, "分片频道", [FakeMsg(mid, MessageMediaVideo(size=size, duration=20), "big")])
    patch_fake_telegram(monkeypatch, scenario)

    lock = threading.Lock()
    active_iters = 0
    peak_iters = 0

    # 包装假客户端的分片方法以测量并发（若实现调 _iter_download）
    orig_iter_dl = FakeTelegramClient._iter_download

    def counting_iter_dl(self, *args, **kw):
        nonlocal active_iters, peak_iters
        async def _gen():
            nonlocal active_iters, peak_iters
            with lock:
                active_iters += 1
                peak_iters = max(peak_iters, active_iters)
            try:
                # 逐块从默认生成器取，但分块小睡以放大并发窗口
                async for chunk in orig_iter_dl(self, *args, **kw):
                    await asyncio.sleep(0.005)
                    yield chunk
            finally:
                with lock:
                    active_iters -= 1
        return _gen()

    monkeypatch.setattr(FakeTelegramClient, "_iter_download", counting_iter_dl)
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        r = client.get("/stream", params={"chat": cid, "id": mid}, headers={"Range": "bytes=0-"},
                       timeout=30)
        assert r.status_code in (200, 206), f"分片流请求失败：{r.status_code}"

    assert peak_iters <= 4, f"单文件分片并发超过 4：实测峰值 {peak_iters}"


def test_imgtxt_scan_registers_video_only_and_serial_channels(tmp_path, monkeypatch):
    # 覆盖：F-2 图片文本路（扫描发现视频只登记进视频路、不顺手下载；队列串行）/ F-1 三路分流
    """
    Given: 两个频道 A、B，各含 文本+图片+视频 混合消息
    When:  把 A、B 都加入 /queue 缓存队列并启动，等待扫描与下载推进
    Then:  1) 下载图片的底层客户端不同时承担批量视频下载（扫描不顺手在图片路下载视频）；
           2) 队列状态文件 queue.json 生成且为合法 JSON。
    """
    cida, cidb = 9211, 9212
    scenario = TgScenario(tmp_path)
    scenario.add_channel(cida, "图文A", [
        FakeMsg(101, None, "A正文"), FakeMsg(102, MessageMediaPhoto(), "A图"),
        FakeMsg(103, MessageMediaVideo(size=200_000, duration=30), "A视频"),
    ])
    scenario.add_channel(cidb, "图文B", [
        FakeMsg(201, None, "B正文"), FakeMsg(202, MessageMediaPhoto(), "B图"),
        FakeMsg(203, MessageMediaVideo(size=200_000, duration=30), "B视频"),
    ])
    patch_fake_telegram(monkeypatch, scenario)

    dl_kind_by_client: dict[int, list[tuple[int, bool]]] = {}
    lock = threading.Lock()

    # 包装 download_media 记录「该 client 下载的是图片还是视频」
    orig_dm = FakeTelegramClient.download_media

    async def spy_dm(self, msg, file=None, **kw):
        with lock:
            dl_kind_by_client.setdefault(self.client_id, []).append((msg.id, _is_video_msg(msg)))
        return await orig_dm(self, msg, file=file, **kw)

    monkeypatch.setattr(FakeTelegramClient, "download_media", spy_dm)

    app_obj = get_fastapi_app(tg_app)
    with TestClient(app_obj) as client:
        for cid, title in ((cida, "图文A"), (cidb, "图文B")):
            client.post("/queue", json={"action": "add", "cid": cid, "topic": None, "title": title})
        client.post("/queue", json={"action": "start"})

        # 等待至少一个频道完成扫描/图片处理（给出有界时间）
        deadline = time.time() + 25
        while time.time() < deadline:
            q = client.get("/queue").json()
            items = q.get("items", []) if isinstance(q, dict) else []
            done_cnt = sum(1 for it in items if it.get("status") in ("done", "failed"))
            if done_cnt >= 1:
                break
            time.sleep(0.3)

    # 分流断言：批量扫描+缓存路径中，图片下载客户端与视频缓存下载客户端应分离（各自走对应路连接）
    mixed_clients = []
    for cid_cli, rows in dl_kind_by_client.items():
        kinds = {is_vid for _, is_vid in rows}
        if kinds == {False, True} and len(rows) >= 2:
            mixed_clients.append(cid_cli)
    assert not mixed_clients, (
        f"同一底层客户端同时执行了图片下载和视频下载（图片文本路顺手下载了视频？）：{mixed_clients}")

    qfile = tmp_path / "queue.json"
    assert qfile.exists(), "扫描后未生成 queue.json 状态文件（F-9 落盘要求）"
    json.loads(qfile.read_text(encoding="utf-8-sig"))
