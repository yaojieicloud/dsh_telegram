# -*- coding: utf-8 -*-
"""REQ-7 资源收口与运行安全验收用例（收集预期红：config.py / roads.py / app.py 未实现）。

依据：
- 设计 §4 不变量 5（_Pipe 客户端暂停 → 背压：取数让位写数，内存有界）、验收标准 10
  （容器上限 / _Pipe 背压 / 日志轮转 / bulk 增量各验证）与 F-6（上限 + 释放路径、单文件 ≤50MB 保留 ≤3 份）。
- REQ-7 §4 安全要求（HTTP 仅绑定 127.0.0.1；session.txt 内容不落日志）。

安全说明：旧版 server.py 模块顶层会启动 5 个真实 worker 线程，故本文件不顶层 import server，
统一通过 _acceptance_support.load_server_safely（先 patch 假 TG 与 tmp_path CACHE 再 import）。
"""

from __future__ import annotations

import importlib
import json
import logging
import logging.handlers
import os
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
    CANDIDATES, FAKE_SESSION_SECRET, FakeMsg, MessageMediaVideo, TgScenario,
    call_bindable, find_pipe_class, get_fastapi_app, load_server_safely,
    patch_fake_telegram, run_sync,
)


def test_pipe_backpressure_blocks_writer_when_client_paused(tmp_path):
    # 覆盖：不变量5（_Pipe 客户端暂停 → 背压：取数让位写数、内存有界）/ 验收标准10 _Pipe 背压
    """
    Given: _Pipe 绑定一个「客户端暂停读取」的 wfile（write 一直阻塞在事件上，TCP 窗口关死模拟）
    When:  取数侧连续向 pipe.write(chunk) 塞入大量 64KB 块，消费者一直不恢复
    Then:  1) 入队写入在完成有界数量后进入背压阻塞：完成计数在两个采样点之间停滞（不再无限接收）；
           2) 停滞时累计接收的块数有界（队列有上限，不是无界 Queue）；
           3) 恢复消费后所有已成功写入的块按 FIFO 顺序到达 wfile，drain 有界返回。
    """
    pipe_cls = find_pipe_class()
    release = threading.Event()
    received: list[bytes] = []
    first_write_entered = threading.Event()

    class BlockedWfile:
        def write(self, data):
            first_write_entered.set()
            # 模拟客户端暂停：阻塞直到 release 被 set
            release.wait(timeout=15)
            received.append(bytes(data))
            return len(data)

        def flush(self):
            pass

    handler = type("FakeHandler", (), {"wfile": BlockedWfile()})()
    pipe = call_bindable(pipe_cls, [
        ((handler,), {}),
        ((), {"handler": handler}),
        ((handler, 16), {}),
        ((handler,), {"maxsize": 16}),
    ])

    def make_chunk(seq: int) -> bytes:
        return seq.to_bytes(4, "big") + b"x" * 65532

    accepted: list[bytes] = []
    lock = threading.Lock()
    # 第 0 块触发进入阻塞写，确保消费侧已卡住
    run_sync(pipe.write(make_chunk(0)))
    with lock:
        accepted.append(make_chunk(0))
    first_write_entered.wait(timeout=3)

    next_seq = {"i": 1}
    stop_producer = threading.Event()
    producer_errors: list[BaseException] = []

    def producer():
        try:
            for _ in range(20000):
                if stop_producer.is_set():
                    break
                with lock:
                    seq = next_seq["i"]
                    next_seq["i"] += 1
                buf = make_chunk(seq)
                run_sync(pipe.write(buf))
                with lock:
                    accepted.append(buf)
        except BaseException as exc:  # 管道关闭等显式异常允许，但不允许无限写入
            producer_errors.append(exc)

    th = threading.Thread(target=producer, daemon=True)
    th.start()

    time.sleep(0.5)
    with lock:
        n1 = len(accepted)
    time.sleep(0.6)
    with lock:
        n2 = len(accepted)

    try:
        # 背压核心：消费侧卡住后，生产侧不能无限快速完成 write —— 必须停滞在队列上限附近
        assert n2 - n1 <= 2, (
            f"消费侧暂停时取数侧未让位（0.6s 内又多塞入 {n2 - n1} 块，累计 {n2} 块）——无背压")
        assert n2 < 5000, f"_Pipe 队列无界堆积风险：已积压 {n2} 块仍未阻塞写侧"
    finally:
        stop_producer.set()
        release.set()
        th.join(timeout=5)

    # 恢复消费后已成功入队的块按 FIFO 顺序完整到达 wfile，drain 有界不抛
    if hasattr(pipe, "drain"):
        run_sync(call_bindable(pipe.drain, [((5.0,), {}), ((), {"timeout": 5.0}), ((), {})]))
    assert received == accepted, (
        f"背压解除后输出字节未按 FIFO 完整交付：期望 {len(accepted)} 块，实收 {len(received)} 块")


def test_dl_locks_container_bounded(tmp_path, monkeypatch):
    # 覆盖：验收标准10 容器上限（_DL_LOCKS 上限 + 释放路径）/ F-6
    """
    Given: server 模块中的 _DL_LOCKS 与锁获取辅助函数
    When:  通过锁获取函数连续获取 20,000 个不同文件路径的锁（并立即释放锁本身）
    Then:  _DL_LOCKS 字典条目数保持有界（远小于 20,000，且不超过 config 声明的容器上限量级）。
    """
    server = load_server_safely(monkeypatch, TgScenario(tmp_path))
    assert hasattr(server, "_dl_lock_for") and hasattr(server, "_DL_LOCKS")
    locks = server._DL_LOCKS
    for i in range(20000):
        lk = server._dl_lock_for(str(tmp_path / f"f_{i}.mp4"))
        with lk:
            pass
    # 上限具体数值 K1 未给（缺口 G-06）→ 断言有界（20,000 次独立 key 未让 dict 涨到万级）
    assert len(locks) < 5000, (
        f"_DL_LOCKS 无上限累积：20,000 个不同路径后字典仍驻留 {len(locks)} 项")


def test_fills_entries_released_after_stream_finish(tmp_path, monkeypatch):
    # 覆盖：验收标准10 容器上限（_FILLS 释放路径）/ BUG-2 §2.4-4（原代码 _FILLS 无删除每播一个留一个）
    """
    Given: 临时缓存目录与假客户端（播放视频可完成或明确失败）
    When:  通过 HTTP /stream 触发 12 个不同视频的单次流缓存填充并等其收尾
    Then:  完成/失败的 fill 槽位被释放或复用，_FILLS 不随已结束流数线性永久增长（<= 上限且 << 12 驻留）。
    """
    scenario = TgScenario(tmp_path)
    scenario.add_channel(9991, "流频道", [
        FakeMsg(6000 + i, MessageMediaVideo(size=128_000, duration=10), "") for i in range(12)
    ])
    server = load_server_safely(monkeypatch, scenario)
    monkeypatch.setattr(server, "CACHE", tmp_path, raising=False)
    monkeypatch.setattr(server, "STREAM_DIR", tmp_path / "streams", raising=False)

    app_obj = get_fastapi_app(tg_app)
    with TestClient(app_obj) as client:
        for i in range(12):
            mid = 6000 + i
            client.get("/stream", params={"chat": 9991, "id": mid},
                       headers={"Range": "bytes=0-"}, timeout=15)
    time.sleep(1.0)
    fills = getattr(server, "_FILLS", None)
    if fills is not None:
        assert len(fills) <= 6, f"_FILLS 未随流结束释放（驻留 {len(fills)} 项，持续增长）"


def test_log_rotation_50mb_and_keep_3(tmp_path, monkeypatch):
    # 覆盖：验收标准10 日志轮转（单文件 ≤50MB、保留 ≤3 份）/ F-6 / §8.4
    """
    Given: 服务日志配置（优先调模块公开 setup_logging，其次检查已挂载的 RotatingFileHandler）
    When:  检查 handler 的 maxBytes / backupCount 参数，并将单文件上限临时调小做实际写入轮转
    Then:  1) handler maxBytes 对应 ≤50MB（50,000,000 或 50MiB）且 backupCount <= 3；
           2) 实际写入超阈值日志后，单个日志文件大小不超限、备份份数有界（≤3 个备份文件）。
    """
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    if hasattr(tg_config, "LOG_DIR"):
        monkeypatch.setattr(tg_config, "LOG_DIR", log_dir, raising=False)

    # 尝试调用公开日志初始化入口（若存在）
    for name in CANDIDATES["log_setup"]:
        fn = getattr(tg_app, name, None) or getattr(tg_roads, name, None)
        if callable(fn):
            try:
                call_bindable(fn, [((str(log_dir),), {}), ((), {}), ((str(log_dir / "server.log"),), {})])
            except TypeError:
                pass
            break

    handlers_found = []
    for lg in [logging.getLogger()] + [logging.getLogger(n) for n in list(logging.Logger.manager.loggerDict)[:200]]:
        for h in lg.handlers:
            if isinstance(h, logging.handlers.RotatingFileHandler):
                handlers_found.append(h)

    # 若尚无 RotatingFileHandler，检查模块里是否有 RotatingFileHandler 构造代码（静态兜底记失败）
    assert handlers_found, (
        "未发现 RotatingFileHandler 日志轮转 handler（要求 server-auto.log 等日志单文件 ≤50MB、保留 ≤3 份）")

    h = handlers_found[0]
    # §3.8 冻结：LOG_MAX_MB=50（二进制 50×1024² 字节）、LOG_BACKUP_COUNT=3（活动文件 + 3 个备份）
    assert h.maxBytes == 50 * 1024 ** 2, f"日志单文件上限不是冻结的 50MB（50×1024²）：maxBytes={h.maxBytes}"
    assert h.backupCount == 3, f"日志备份份数应为冻结值 3，实际 backupCount={h.backupCount}"

    # 行为验证（临时缩到 32KB 上限，避免写 50MB 测试文件）
    monkeypatch.setattr(h, "maxBytes", 32 * 1024)
    # 独立 Logger 实例（不注册到全局 Logger.manager），测试结束移除 handler 不污染其他用例
    test_logger = logging.Logger("acceptance.rotation.isolated", level=logging.INFO)
    test_logger.propagate = False
    test_logger.addHandler(h)
    try:
        for i in range(400):
            test_logger.info("rotation-payload %d %s", i, "x" * 200)
        h.flush()
    finally:
        test_logger.removeHandler(h)

    base = Path(h.baseFilename)
    dir_files = list(base.parent.glob(base.name + "*"))
    backups = [p for p in dir_files if p != base]
    assert len(backups) <= 3, f"日志备份份数超过 3 份：{len(backups)}（目录 {dir_files}）"
    for p in dir_files:
        if p.is_file():
            assert p.stat().st_size <= 256 * 1024, f"轮转后文件仍明显超上限：{p.name}={p.stat().st_size}"


def test_bulk_index_incremental_no_full_rescan_no_missed_change(tmp_path, monkeypatch):
    # 覆盖：验收标准10 bulk 增量重建（替代 60s 全量 walk）/ F-6 / K9 §2 不漏变更
    """
    Given: 临时 bulk 目录含 8 个频道目录、每目录 6 个带 manifest 的文件，已做首次索引
    When:  只在 1 个频道目录新增 1 个文件（mtime 变化），触发增量刷新；统计 os.path.getsize 调用次数
    Then:  1) 新文件正确出现在 bulk 索引（增量不漏变更）；
           2) 未变更目录中的文件未被逐个重新 getsize 全量扫（getsize 次数 << 全量 54 个文件数）。
    """
    server = load_server_safely(monkeypatch, TgScenario(tmp_path))
    bulk_root = tmp_path / "bulk"
    bulk_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "BULK_ROOT", str(bulk_root), raising=False)

    for c in range(8):
        d = bulk_root / f"chan_{c}"
        d.mkdir()
        entries = []
        for i in range(6):
            mid = 100 + i
            fname = f"{mid}_vid.mp4"
            (d / fname).write_bytes(b"0" * 100)
            entries.append({"link": f"t.me/c/{9000 + c}/{mid}", "file": fname})
        (d / "manifest.json").write_text(json.dumps(entries), encoding="utf-8")

    # 首次全量构建建立基线
    if hasattr(server, "_bulk_index_build"):
        server._bulk_index_build()

    # 新增变更
    target_dir = bulk_root / "chan_3"
    (target_dir / "999_vid.mp4").write_bytes(b"new" * 100)
    entries = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
    entries.append({"link": "t.me/c/9003/999", "file": "999_vid.mp4"})
    (target_dir / "manifest.json").write_text(json.dumps(entries), encoding="utf-8")
    # 推进目录 mtime（部分文件系统分辨率粗，显式 utime 保证 mtime 变化）
    os.utime(target_dir, (time.time() + 2, time.time() + 2))

    orig_getsize = os.path.getsize
    getsize_calls: list[str] = []

    def counting_getsize(p):
        getsize_calls.append(str(p))
        return orig_getsize(p)

    # 找增量刷新入口：优先非 _bulk_index_build 的增量函数，找不到则调 _bulk_index（带 t 过期）
    refresh_fn = None
    for name in ("_bulk_index_incremental", "_bulk_index_refresh_once", "bulk_index_incremental",
                 "_bulk_index_update", "_bulk_index_build"):
        cand = getattr(server, name, None)
        if callable(cand):
            refresh_fn = cand
            break
    if refresh_fn is None:
        refresh_fn = lambda: (server._BULK_INDEX_MEM.__setitem__("t", 0.0), server._bulk_index())

    monkeypatch.setattr(os.path, "getsize", counting_getsize)
    getsize_calls.clear()
    refresh_fn()

    imap = getattr(server, "_BULK_INDEX_MEM", {}).get("map", {})
    assert (9003, 999) in imap or any("999_vid.mp4" in str(v) for v in imap.values()), (
        "bulk 增量重建漏掉了新增文件 (9003, 999)")
    # 全量扫描需对 ~48 个文件逐个 getsize；增量只检查变更目录应明显少于此
    assert len(getsize_calls) < 20, (
        f"bulk 刷新仍做了全量文件遍历扫描（本次 getsize 调用 {len(getsize_calls)} 次）")


def test_session_secret_never_logged_and_loopback_host(tmp_path, monkeypatch, caplog, capsys):
    # 覆盖：REQ-7 §4 安全要求（session.txt 不落日志、不打印；HTTP 仅绑 127.0.0.1）
    """
    Given: 临时假 session.txt 内容含已知标记字符串 FAKE_SESSION_SECRET，客户端连接/请求失败
    When:  触发浏览查新失败、下载失败并收集 caplog、stdout/stderr、临时缓存目录内所有 .log 文件
    Then:  任何日志输出与落盘日志文件中均不包含 FAKE_SESSION_SECRET；
           且 HTTP 服务绑定地址配置为 127.0.0.1（不是 0.0.0.0 对外监听）。
    """
    scenario = TgScenario(tmp_path)
    scenario.add_channel(9301, "安全频道", [FakeMsg(1, None, "secret-test")])
    patch_fake_telegram(monkeypatch, scenario)

    def fail_with_session_context(cl, kind, info):
        if kind in ("get_messages", "rpc", "connect"):
            # 模拟连接层失败；若业务代码把 session 字符串拼进异常或日志会被本用例抓到
            raise ConnectionError("模拟连接失败（携带 session 上下文）")
        return None

    scenario.on_call = fail_with_session_context
    app_obj = get_fastapi_app(tg_app)

    with caplog.at_level(logging.DEBUG):
        with TestClient(app_obj) as client:
            client.get("/messages", params={"id": 9301, "limit": 5})

    captured = capsys.readouterr()
    all_text = caplog.text + "\n" + captured.out + "\n" + captured.err
    for p in tmp_path.rglob("*.log"):
        all_text += "\n" + p.read_text(encoding="utf-8", errors="replace")
    assert FAKE_SESSION_SECRET not in all_text, "安全违规：session.txt 会话内容出现在了日志输出中"

    # 绑定地址检查：模块常量或 server 源码/入口不得把监听绑到 0.0.0.0
    for modname in ("app", "roads", "config", "server"):
        try:
            m = importlib.import_module(modname)
        except ImportError:
            continue
        for attr in ("HOST", "BIND_HOST", "host"):
            val = getattr(m, attr, None)
            if isinstance(val, str):
                assert val != "0.0.0.0", f"{modname}.{attr} 绑到了 0.0.0.0（违反仅绑 127.0.0.1）"
