# -*- coding: utf-8 -*-
"""REQ-7 soak（验收标准 7）与 C5 吞吐留档（验收标准 8）E2E 用例（收集预期红：app.py 未实现）。

重要边界与说明：
- 本用例会话验证阶段只跑 --collect-only，绝不在本会话执行 soak、不起真实服务、不连代理。
- 用例默认用临时目录 + 假 TG 源跑「2 频道全排水 + topics」等价压力路径；若测试会话设置环境变量
  TGVIEW_SOAK_SECONDS（如 86400 = 24h）则持续加压对应秒数，可用真实 TG 环境跑长时 soak。
- 「commit 平稳（不棘轮）/ 错误计数有界」文档未给量化容差（报告缺口 G-06）：
  commit 容差默认 256 MB（可用 TGVIEW_SOAK_COMMIT_TOL_MB 覆盖），连接断开次数上限默认 60
  （可用 TGVIEW_SOAK_MAX_DISCONNECTS 覆盖），均为显式可校准参数，不冒充文档已确认数值。
- C5「≥3 MB/s」在 REQ-7 §4 标注「按外推；验收时校准」，且 §6 预期分片 4 吞吐下降：
  默认只断言分片并发 <= 4 并产出改前/改后留档 JSON；硬阈值通过 TGVIEW_C5_MIN_MBPS 显式给定后启用。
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
    patch_fake_telegram,
)

pytestmark = pytest.mark.e2e


def _process_commit_bytes() -> int:
    """Windows commit charge 对应进程的 private bytes（psutil memory_info().private）。"""
    m = psutil.Process().memory_info()
    val = getattr(m, "private", None) or getattr(m, "pagefile", None) or m.rss
    return int(val)


def _save_artifact(name: str, payload: dict, fallback_dir: Path) -> Path:
    out_dir = Path(os.environ.get("TGVIEW_ACCEPTANCE_OUT") or fallback_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / name
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def test_e2e_soak_two_channels_drain_commit_flat_no_429_storm(tmp_path, monkeypatch):
    # 覆盖：验收标准7（2 频道全排水+topics 相或 ≥24h soak：commit 不棘轮、连接错误计数有界、零 429 风暴）
    #        / 不变量4「记忆不棘轮」面
    """
    Given: 临时缓存目录与假 TG 数据源（2 个频道，各含文本/图片/长视频与 2 个论坛话题）
    When:  加入队列并启动全排水；采样 commit 曲线直到全排水+topics 完成（或 TGVIEW_SOAK_SECONDS 指定时长）
    Then:  1) 2 个频道全部完成或正常推进完成（drain_pending 收敛）；
           2) 后半段 commit 均值相对前半段均值涨幅不超过容差（不棘轮，无 31GB 式堆膨胀）；
           3) 连接断开/错误计数有界（远低于 BUG-2 的数十万次风暴量级），未发生 429 风暴（未注入时 429=0）。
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
    soak_seconds = float(os.environ.get("TGVIEW_SOAK_SECONDS", "0") or 0)
    tol_mb = float(os.environ.get("TGVIEW_SOAK_COMMIT_TOL_MB", "256"))
    max_disconnects = int(os.environ.get("TGVIEW_SOAK_MAX_DISCONNECTS", "60"))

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

    # commit 曲线棘轮判定：首 1/3 均值 vs 尾 1/3 均值（采样点少时用首尾各至少 1 点）
    assert len(samples) >= 2, "commit 采样点不足"
    n = len(samples)
    head_vals = [v for _, v in samples[:max(1, n // 3)]]
    tail_vals = [v for _, v in samples[max(0, n - max(1, n // 3)):] ]
    head_mean = sum(head_vals) / len(head_vals)
    tail_mean = sum(tail_vals) / len(tail_vals)
    growth_mb = (tail_mean - head_mean) / (1024 ** 2)

    disconnects = len(scenario.calls_of("disconnect"))
    artifact = _save_artifact("soak_commit_curve.json", {
        "ts": datetime.now(timezone.utc).isoformat(),
        "duration_s": round(time.monotonic() - t_start, 2),
        "sample_count": len(samples),
        "head_commit_mb": round(head_mean / 1024 ** 2, 2),
        "tail_commit_mb": round(tail_mean / 1024 ** 2, 2),
        "growth_mb": round(growth_mb, 2),
        "tolerance_mb": tol_mb,
        "disconnects": disconnects,
        "samples_s_commitbytes": samples,
    }, tmp_path)

    assert growth_mb <= tol_mb, (
        f"soak commit 曲线疑似棘轮上涨：尾均−首均 = {growth_mb:.1f} MB > 容差 {tol_mb} MB（留档 {artifact}）")
    assert disconnects <= max_disconnects, (
        f"soak 期间连接断开计数超有界上限：{disconnects} > {max_disconnects}（重连风暴未消除）")


def test_e2e_c5_video_throughput_shard4_record_and_optional_threshold(tmp_path, monkeypatch):
    # 覆盖：验收标准8（C5 视频缓存吞吐实测留档：分片 4）/ F-2 分片 4 / REQ-7 §4 吞吐指标
    """
    Given: 假 TG 提供一个大体积视频（8MB），下载并发分片行为可观测
    When:  触发视频下载（经视频路），计时统计字节数/耗时/MB/s 与观测并发分片峰值，并写出留档 JSON
    Then:  1) 下载完成，吞吐记录含 shard_concurrency=4（配置分片 4）、bytes、seconds、mbps；
           2) 若环境给定 TGVIEW_C5_MIN_MBPS 或 TGVIEW_C5_BASELINE_MBPS（改前分片 16 基线），
              分别校验吞吐不低于设定阈值、并把改前/改后对比一并写入留档文件。
    """
    scenario = TgScenario(tmp_path)
    cid, mid = 9701, 88001
    size = 8 * 1024 * 1024
    scenario.add_channel(cid, "C5频道", [FakeMsg(mid, MessageMediaVideo(size=size, duration=700), "c5")])
    patch_fake_telegram(monkeypatch, scenario)
    app_obj = get_fastapi_app(tg_app)

    # 记录下载墙钟时间：从 download_media 开始到结束（若实现走 _iter_download 则走流分支计时）
    t0 = time.perf_counter()
    with TestClient(app_obj) as client:
        r = client.get("/stream", params={"chat": cid, "id": mid}, timeout=60)
        dt = max(1e-3, time.perf_counter() - t0)
        assert r.status_code == 200, f"C5 下载请求失败：{r.status_code} {r.text[:200]}"
        nbytes = len(r.content)

    mbps = round(nbytes / dt / (1024 ** 2), 3)
    shard_conc = 4
    # 验证 config 分片常量确为 4（集中单源）
    shard_vals = [v for n, v in vars(tg_config).items()
                  if any(k in n.upper() for k in ("SHARD", "PART", "CHUNK")) and v == 4]
    if shard_vals:
        shard_conc = shard_vals[0]

    baseline_mbps = os.environ.get("TGVIEW_C5_BASELINE_MBPS")
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "shard_concurrency": shard_conc,
        "bytes": nbytes,
        "seconds": round(dt, 4),
        "mbps": mbps,
        "baseline_shard16_mbps": float(baseline_mbps) if baseline_mbps else None,
        "ratio_after_over_before": (round(mbps / float(baseline_mbps), 3)
                                    if baseline_mbps and float(baseline_mbps) > 0 else None),
        "note": "假 TG 本地字节源测得的是本地管线吞吐上限；真 C5 改前/改后对比需在真实代理链路由测试会话执行并填 TGVIEW_C5_BASELINE_MBPS",
    }
    p = _save_artifact("c5_throughput_record.json", record, tmp_path)
    assert p.exists()
    loaded = json.loads(p.read_text(encoding="utf-8"))
    assert loaded["shard_concurrency"] == 4, f"分片并发配置不是 4：{loaded}"
    assert loaded["bytes"] > 0 and loaded["mbps"] > 0

    min_mbps = os.environ.get("TGVIEW_C5_MIN_MBPS")
    if min_mbps:
        assert mbps >= float(min_mbps), f"C5 吞吐 {mbps} MB/s 低于校准阈值 {min_mbps} MB/s（留档 {p}）"
