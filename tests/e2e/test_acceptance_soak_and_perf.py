# -*- coding: utf-8 -*-
"""REQ-7 soak（验收标准 7）与 C5 视频缓存吞吐留档（验收标准 8）E2E 用例（收集预期红：app.py 未实现；开发实现完成前运行会红，属预期）。

口径（阿垚缺口拍板 D8(f)，2026-12-28）：
- soak 正式放行 = **2 频道全排水 + topics 相**（≥24h 连续 soak 为可选加测，不作放行硬门槛）：
  commit 容差 256 MB（尾窗均值 ≤ 首窗均值 + 256MB **且全程曲线不单调增长**）+ 连接断连 ≤60 次/24h 等效 + 零 429 风暴。
  容差/断连上限可用 TGVIEW_SOAK_COMMIT_TOL_MB / TGVIEW_SOAK_MAX_DISCONNECTS 显式覆盖（默认即冻结口径）。
  TGVIEW_SOAK_SECONDS（如 86400）设置时为可选加测：持续加压对应秒数。
- C5 测的是**视频缓存下载吞吐**（视频路缓存下载任务，分片 4）：改后实测由本用例留档；改前基线在 b772a70
  （硬切前 commit，分片 16）实测，经 TGVIEW_C5_BASELINE_MBPS 传入一并留档；≥3 MB/s 仅参考线
  （TGVIEW_C5_MIN_MBPS 只记录达标与否，不作硬门禁，过不过阿垚验收时定）。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
SUPPORT_DIR = Path(__file__).resolve().parents[1] / "tgview_api"
for _p in (str(TGVIEW_DIR), str(SUPPORT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app as tg_app  # noqa: E402
import config as tg_config  # noqa: E402,F401

from _acceptance_support import (  # noqa: E402
    FakeMsg, MessageMediaPhoto, MessageMediaVideo, TgScenario, get_fastapi_app,
    patch_fake_telegram, wait_until,
)

pytestmark = pytest.mark.e2e

COMMIT_TOL_MB = 256          # D8(f) 冻结容差
MAX_DISCONNECTS_PER_24H = 60  # D8(f) 冻结断连上限（24h 等效）
C5_REFERENCE_MBPS = 3.0       # 仅参考线
MONOTONIC_STEP_MB = 8         # 「单调增长」判定：相邻窗口均值全部上涨超过该步长才算单调增长（过滤噪声）


def _process_commit_bytes() -> int:
    """Windows commit charge 对应进程的 private bytes（psutil memory_info().private）。"""
    m = psutil.Process().memory_info()
    val = getattr(m, "private", None) or getattr(m, "pagefile", None) or m.rss
    return int(val)


def _window_means(samples: list[tuple[float, int]], windows: int) -> list[float]:
    """把采样序列等分成 windows 个窗口，返回各窗口 commit 均值（字节）。"""
    n = len(samples)
    k = max(1, min(windows, n))
    means = []
    for i in range(k):
        lo, hi = (i * n) // k, ((i + 1) * n) // k
        vals = [v for _, v in samples[lo:hi]] or [samples[lo][1]]
        means.append(sum(vals) / len(vals))
    return means


def _save_artifact(name: str, payload: dict, fallback_dir: Path) -> Path:
    out_dir = Path(os.environ.get("TGVIEW_ACCEPTANCE_OUT") or fallback_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / name
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def test_e2e_soak_two_channels_drain_commit_flat_no_429_storm(tmp_path, monkeypatch):
    # 覆盖：验收标准7（D8(f)：正式放行 = 2 频道全排水+topics 相，24h 为可选加测：commit 不棘轮、断连 ≤60/24h 等效、零 429 风暴）
    #        / 不变量4「内存不棘轮」面
    """
    Given: 临时缓存目录与假 TG 数据源（2 个频道，各含文本/图片/长视频与 2 个论坛话题）
    When:  加入队列并启动全排水；采样 commit 曲线直到全排水+topics 完成（或 TGVIEW_SOAK_SECONDS 指定的可选加测时长）
    Then:  1) 2 个频道全部完成（drain_pending 收敛）；
           2) 尾窗 commit 均值 ≤ 首窗均值 + 256MB，且全程窗口均值**不单调增长**（不棘轮）；
           3) 连接断开计数 ≤60 次/24h 等效（远低于 BUG-2 风暴量级），未发生 429 风暴（未注入时 429=0）。
    """
    scenario = TgScenario(tmp_path)
    cids = [9601, 9602]
    for idx, cid in enumerate(cids):
        msgs = []
        for i in range(20):
            msgs.append(FakeMsg(1000 * (idx + 1) + i, None, f"频道{cid}文本{i}"))
            if i % 4 == 0:
                msgs.append(FakeMsg(5000 * (idx + 1) + i, MessageMediaPhoto(), f"图{i}"))
            if i % 8 == 0:
                # duration=700 > 默认 video_min 600，纳入视频排水
                msgs.append(FakeMsg(9000 * (idx + 1) + i,
                                    MessageMediaVideo(size=64 * 1024, duration=700), f"视频{i}"))
        scenario.add_channel(cid, f"soak频道{cid}", msgs)

    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)
    samples: list[tuple[float, int]] = []
    soak_seconds = float(os.environ.get("TGVIEW_SOAK_SECONDS", "0") or 0)   # 可选加测
    tol_mb = float(os.environ.get("TGVIEW_SOAK_COMMIT_TOL_MB", str(COMMIT_TOL_MB)))
    max_disconnects = int(os.environ.get("TGVIEW_SOAK_MAX_DISCONNECTS", str(MAX_DISCONNECTS_PER_24H)))

    t_start = time.monotonic()
    with TestClient(app_obj) as client:
        for cid in cids:
            client.post("/queue", json={"action": "add", "cid": cid, "topic": None,
                                        "title": scenario.channels[cid]["title"]})
        client.post("/queue", json={"action": "start"})

        deadline_drain = time.monotonic() + 120
        while time.monotonic() < deadline_drain:
            q = client.get("/queue").json()
            items = q.get("items", []) if isinstance(q, dict) else []
            statuses = [it.get("status") for it in items]
            samples.append((time.monotonic() - t_start, _process_commit_bytes()))
            if len(items) >= 2 and all(s == "done" for s in statuses):
                break
            time.sleep(0.5)

        # 若指定长 soak 时长，继续周期产生浏览/缓存负载直到累计达到时长
        if soak_seconds > 0:
            end_t = time.monotonic() + soak_seconds
            k = 0
            while time.monotonic() < end_t:
                client.get("/messages", params={"id": cids[k % 2], "limit": 20})
                samples.append((time.monotonic() - t_start, _process_commit_bytes()))
                k += 1
                time.sleep(2.0)

        q_final = client.get("/queue").json()

    # 排水完成断言（假源本地内存落盘，正常应在 120s 内 done）
    items_final = q_final.get("items", []) if isinstance(q_final, dict) else []
    done_items = [it for it in items_final if it.get("status") == "done"]
    assert len(done_items) == 2, f"2 频道全排水未全部完成：{[(it.get('id'), it.get('status')) for it in items_final]}"

    # commit 曲线棘轮判定（D8(f)）：尾 1/3 均值 − 首窗均值 ≤ 256MB，且全程窗口均值不单调增长
    assert len(samples) >= 2, "commit 采样点不足"
    n = len(samples)
    head_vals = [v for _, v in samples[:max(1, n // 3)]]
    tail_vals = [v for _, v in samples[max(0, n - max(1, n // 3)):]]
    head_mean = sum(head_vals) / len(head_vals)
    tail_mean = sum(tail_vals) / len(tail_vals)
    growth_mb = (tail_mean - head_mean) / (1024 ** 2)

    win_means_mb = [m / 1024 ** 2 for m in _window_means(samples, windows=6)]
    steps = [b - a for a, b in zip(win_means_mb, win_means_mb[1:])]
    monotonic_growth = bool(steps) and all(s > MONOTONIC_STEP_MB for s in steps)

    duration_s = time.monotonic() - t_start
    disconnects = len(scenario.calls_of("disconnect"))
    disconnects_per_24h_equiv = disconnects * 86400 / max(duration_s, 1e-6)
    artifact = _save_artifact("soak_commit_curve.json", {
        "ts": datetime.now(timezone.utc).isoformat(),
        "release_scope": "2 channels full drain + topics" + (" + optional soak" if soak_seconds > 0 else ""),
        "duration_s": round(duration_s, 2),
        "sample_count": len(samples),
        "head_commit_mb": round(head_mean / 1024 ** 2, 2),
        "tail_commit_mb": round(tail_mean / 1024 ** 2, 2),
        "growth_mb": round(growth_mb, 2),
        "tolerance_mb": tol_mb,
        "window_means_mb": [round(x, 2) for x in win_means_mb],
        "monotonic_growth": monotonic_growth,
        "disconnects": disconnects,
        "disconnects_per_24h_equiv": round(disconnects_per_24h_equiv, 2),
        "samples_s_commitbytes": samples,
    }, tmp_path)

    assert growth_mb <= tol_mb, (
        f"soak commit 曲线疑似棘轮上涨：尾均−首均 = {growth_mb:.1f} MB > 容差 {tol_mb} MB（留档 {artifact}）")
    assert not monotonic_growth, (
        f"soak commit 窗口均值全程单调增长（不棘轮不变量被破坏）：{[round(x, 1) for x in win_means_mb]} MB（留档 {artifact}）")
    assert disconnects <= max_disconnects, (
        f"soak 期间连接断开计数超有界上限：{disconnects} > {max_disconnects}"
        f"（24h 等效 {disconnects_per_24h_equiv:.1f}/24h；重连风暴未消除）")


def test_e2e_c5_video_cache_throughput_shard4_record_and_optional_threshold(tmp_path, monkeypatch):
    # 覆盖：验收标准8（D8(f)：C5 = 视频缓存下载吞吐实测留档，分片 4；改前基线 b772a70 分片 16 实测经 env 传入；
    #        ≥3 MB/s 仅参考线）/ F-2 分片 4 / REQ-7 §4 吞吐指标
    """
    Given: 假 TG 提供一个大体积视频（8MB），视频路缓存下载任务（分片 4）写盘可观测
    When:  入队该频道并启动视频路缓存下载，从触发到下载完成计时，统计 bytes / seconds / MB/s 并写留档 JSON
    Then:  1) 下载完成且写盘字节数 == 视频大小；留档含 shard_concurrency=VIDEO_PARTS(=4)、bytes、seconds、mbps；
           2) 改前基线 TGVIEW_C5_BASELINE_MBPS（b772a70 实测）若给定则一并写入留档并算改后/改前比；
           3) ≥3 MB/s 只记录 reference_3mbps_met；TGVIEW_C5_MIN_MBPS 若给定也只记录达标与否，不作硬门禁。
    """
    assert getattr(tg_config, "VIDEO_PARTS", None) == 4, "config.VIDEO_PARTS 应为冻结值 4"
    scenario = TgScenario(tmp_path)
    cid, mid = 9701, 88001
    size = 8 * 1024 * 1024
    scenario.add_channel(cid, "C5频道", [FakeMsg(mid, MessageMediaVideo(size=size, duration=700), "c5")])
    patch_fake_telegram(monkeypatch, scenario)

    written = {"bytes": 0, "done_at": None}

    def write_full_video(cl, msg, file):
        """假源按视频真实大小写盘（路径或文件对象），记录完成时刻，供吞吐计时。"""
        payload = b"v" * (256 * 1024)
        target = file if hasattr(file, "write") else open(str(file), "wb")
        try:
            remaining = size
            while remaining > 0:
                chunk = payload[:min(len(payload), remaining)]
                target.write(chunk)
                remaining -= len(chunk)
        finally:
            if target is not file:
                target.close()
        written["bytes"] = size
        written["done_at"] = time.perf_counter()
        return file if hasattr(file, "write") else str(file)

    scenario.on_download = write_full_video
    app_obj = get_fastapi_app(tg_app)

    with TestClient(app_obj) as client:
        t0 = time.perf_counter()
        # 视频路缓存下载任务：入队 + start（非 /stream 在线播放——C5 测的是缓存下载吞吐）
        client.post("/queue", json={"action": "add", "cid": cid, "topic": None, "title": "C5频道"})
        client.post("/queue", json={"action": "start"})
        wait_until(lambda: written["done_at"] is not None, timeout=90, poll=0.25,
                   what="视频路缓存下载任务完成写盘")
        # 等任务状态收敛（done 或等价），确保计时覆盖整个缓存下载任务而非仅首个分片
        wait_until(lambda: all(
            it.get("status") in ("done", "failed") for it in client.get("/queue").json().get("items", [])),
            timeout=60, poll=0.25, what="C5 缓存任务状态收敛")
        t_done = time.perf_counter()

    dt = max(1e-3, t_done - t0)
    nbytes = written["bytes"]
    mbps = round(nbytes / dt / (1024 ** 2), 3)
    shard_conc = tg_config.VIDEO_PARTS

    baseline_mbps = os.environ.get("TGVIEW_C5_BASELINE_MBPS")
    min_mbps = os.environ.get("TGVIEW_C5_MIN_MBPS")
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "measure": "video_cache_download_throughput",   # 视频缓存下载（非 /stream 在线播放）
        "shard_concurrency": shard_conc,
        "bytes": nbytes,
        "seconds": round(dt, 4),
        "mbps": mbps,
        "baseline_commit": "b772a70",
        "baseline_shard16_mbps": float(baseline_mbps) if baseline_mbps else None,
        "ratio_after_over_before": (round(mbps / float(baseline_mbps), 3)
                                    if baseline_mbps and float(baseline_mbps) > 0 else None),
        "reference_3mbps": C5_REFERENCE_MBPS,
        "reference_3mbps_met": mbps >= C5_REFERENCE_MBPS,   # 仅参考线，不作门禁
        "min_mbps_env": float(min_mbps) if min_mbps else None,
        "min_mbps_env_met": (mbps >= float(min_mbps)) if min_mbps else None,
        "note": "假 TG 本地字节源测得的是本地管线吞吐上限；真 C5 改前（b772a70，分片 16）/改后（分片 4）"
                "对比需在真实代理链路由测试会话执行并填 TGVIEW_C5_BASELINE_MBPS；≥3 MB/s 仅参考线，过不过阿垚验收时定",
    }
    p = _save_artifact("c5_throughput_record.json", record, tmp_path)
    assert p.exists()
    loaded = json.loads(p.read_text(encoding="utf-8"))
    assert loaded["shard_concurrency"] == 4, f"分片并发配置不是 4：{loaded}"
    assert loaded["bytes"] == size, f"缓存下载写盘字节数与视频大小不符：{loaded['bytes']} != {size}"
    assert loaded["mbps"] > 0
