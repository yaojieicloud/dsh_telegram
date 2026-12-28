# -*- coding: utf-8 -*-
"""soak_harness.py — soak / C5 装置（REQ-7-1-11）。

正式放行口径（D8(f)）：2 频道全排水 + topics 相完成；commit 容差 256 MB（尾窗均值 ≤ 首窗均值 + 256MB 且不单调增长）；
连接断连 ≤60 次/24h 等效；零 429 风暴。24h 连续 soak 为可选加测（TGVIEW_SOAK_SECONDS=86400）。

用法：
  python tests/e2e/soak_harness.py                 # 假 TG（_fake_tg）跑正式口径，报告打印 + 写 JSON
  python tests/e2e/soak_harness.py --real --channels 9001,9002 --seconds 1800
                                                   # 真机：默认缓存目录/端口、真实会话；C5 吞吐取 bulk 新增视频
C5 说明：测的是视频缓存下载吞吐（视频路、分片 4），不是 /stream 播放吞吐；≥3 MB/s 仅参考线。
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import conftest as C  # noqa: E402

COMMIT_TOLERANCE = 256 * 1024 * 1024
DISCONNECT_LIMIT_24H = 60


def _log_counts(cache):
    import re
    p = os.path.join(cache, "server.log")
    text = ""
    if os.path.exists(p):
        text = open(p, encoding="utf-8", errors="replace").read()
    return {"reconnects": text.count("已换新连接"),
            "rate429": len(re.findall(r"连续 \d+ 次 429", text)),
            "halt": text.count("HALT")}


def _video_bytes(cache, since_ts=None):
    root = os.path.join(cache, "bulk")
    total = 0
    n = 0
    for dp, _dn, fns in os.walk(root):
        for fn in fns:
            if fn.lower().endswith((".mp4", ".mkv", ".webm", ".mov")):
                p = os.path.join(dp, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if since_ts is None or st.st_mtime >= since_ts:
                    total += st.st_size
                    n += 1
    return total, n


def run_soak(svc, channels=(9001, 9002), sample_s=2.0, max_seconds=1800, since_ts=None):
    """enqueue → start → 等全部 done（含 topics 相）→ 采样 commit 曲线 → 判定。"""
    for cid in channels:
        svc.post("/queue", {"action": "add", "cid": cid, "topic": None, "title": "频道%s" % cid})
    svc.post("/queue", {"action": "start"})
    samples = []
    t0 = time.time()
    done = False
    last = None
    while time.time() - t0 < max_seconds:
        samples.append((time.time() - t0, svc.commit_bytes()))
        _st, q, _h = svc.get("/queue")
        last = q
        items = [i for i in q["items"] if int(i["cid"]) in channels]
        if items and all(i["status"] == "done" and i["phase"] == "done" for i in items):
            done = True
            break
        time.sleep(sample_s)
    elapsed = time.time() - t0
    vals = [v for _t, v in samples if v > 0]
    n = len(vals)
    head = sum(vals[: max(1, n // 3)]) / max(1, n // 3) if n else 0
    tail = sum(vals[-max(1, n // 3):]) / max(1, n // 3) if n else 0
    # 单调增长判定：允许 32MB 抖动，连续上涨段超过 1/3 样本视为单调
    rises = sum(1 for a, b in zip(vals, vals[1:]) if b > a + 32 * 1024 * 1024)
    monotonic = n > 2 and rises > n // 3
    logs = _log_counts(svc.cache)
    vid_bytes, vid_n = _video_bytes(svc.cache, since_ts)
    # svc.calls 读服务缓存的 fake_calls.jsonl：假世界模式有 RPC 记录、真机模式无该文件返 []（无需 env 守卫——
    # 守卫查的是 pytest 进程 env，而 TGVIEW_CONNECT 只设在服务子进程 env，会误判成空）。
    dl_calls = [c for c in svc.calls("download_media") if c.get("road") == "video"]
    if len(dl_calls) >= 2:
        span = max(1e-6, dl_calls[-1]["t"] - dl_calls[0]["t"])
        mbps = vid_bytes / 1048576 / span
    else:
        mbps = None
    # 真重连数优先读 /queue 的 roads_info.reconnects（= Road.reconnects，启动建连不计入）；
    # 日志里的"已换新连接"首次建连也打，不能直接当重连数——仅老服务无 roads_info 时回落。
    roads_info = (last or {}).get("roads_info") or {}
    rec_map = roads_info.get("reconnects")
    true_reconnects = sum(rec_map.values()) if isinstance(rec_map, dict) else logs["reconnects"]
    recon_24h = true_reconnects * 86400 / max(1.0, elapsed)
    report = {
        "profile": "2 channels full drain + topics" if len(channels) == 2 else "%d channels" % len(channels),
        "done": done, "elapsed_s": round(elapsed, 1), "samples": len(samples),
        "commit_head_mean_bytes": int(head), "commit_tail_mean_bytes": int(tail),
        "commit_delta_bytes": int(tail - head), "commit_tolerance_bytes": COMMIT_TOLERANCE,
        "commit_ok": (tail <= head + COMMIT_TOLERANCE) and not monotonic,
        "monotonic_growth": monotonic, "reconnects": true_reconnects,
        "reconnects_24h_equiv": round(recon_24h, 1), "reconnects_ok": recon_24h <= DISCONNECT_LIMIT_24H,
        "rate429": logs["rate429"], "halt": logs["halt"], "zero_429_storm": logs["rate429"] == 0 and logs["halt"] == 0,
        "c5_video_cache": {"bytes": vid_bytes, "files": vid_n, "mb_per_s": (round(mbps, 2) if mbps else None),
                           "reference_line_mb_per_s": 3.0, "note": "视频缓存下载吞吐（分片 4）；≥3 MB/s 仅参考线"},
        "items": [{"cid": i["cid"], "status": i["status"], "phase": i["phase"], "progress": i["progress"]} for i in (last or {}).get("items", [])],
        "roads": (last or {}).get("roads"),
        "ts": time.time(),
    }
    report["PASS"] = bool(done and report["commit_ok"] and report["reconnects_ok"] and report["zero_429_storm"])
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="真机：默认缓存/端口/真实会话（无假注入）")
    ap.add_argument("--channels", default="9001,9002")
    ap.add_argument("--seconds", type=float, default=1800, help="最长等待（24h 加测用 TGVIEW_SOAK_SECONDS 或 --seconds 86400）")
    ap.add_argument("--sample", type=float, default=2.0)
    ap.add_argument("--report", default=os.environ.get("TGVIEW_SOAK_REPORT", ""))
    a = ap.parse_args()
    channels = [int(x) for x in a.channels.split(",") if x.strip()]
    if a.real:
        cache = os.environ.get("TGVIEW_CACHE", r"D:\dsh-tgview-cache")
        port = int(os.environ.get("TGVIEW_PORT", "35999"))
        svc = C.Service(cache, port, extra_env={"TGVIEW_CONNECT": "", "TGVIEW_VERIFY": ""})
        svc.start()
        owned = True
    else:
        import tempfile
        cache = tempfile.mkdtemp(prefix="tgv-soak-")
        svc = C.Service(cache, C.free_port()).start()
        owned = True
    try:
        since = time.time()
        rep = run_soak(svc, channels=channels, sample_s=a.sample, max_seconds=a.seconds, since_ts=since)
    finally:
        if owned:
            svc.stop()
    out = json.dumps(rep, ensure_ascii=False, indent=1)
    print(out)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            f.write(out)
    sys.exit(0 if rep["PASS"] else 1)


if __name__ == "__main__":
    main()
