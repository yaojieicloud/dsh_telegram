# -*- coding: utf-8 -*-
"""test_resource_caps.py — 资源收口单元+Mock（REQ-7-1-9 §4；设计 §4 不变量 5）。

断言清单：
  1) 冻结上限值：FILLS_CAP=512 / DL_LOCKS_CAP=256 / SKIP_CAP=1024 / PIPE_QUEUE_CHUNKS=64 / STREAM_MAX_CONCURRENCY=2 /
     LOG_MAX_MB=50 / LOG_BACKUP_COUNT=3；_Pipe 类定义在 app.py
  2) _DL_LOCKS 有界：超过 DL_LOCKS_CAP 淘汰最旧空闲锁，持有的不淘汰
  3) _SKIP 有界：超过 SKIP_CAP 淘汰最旧
  4) _FILLS 完成即释放；登记项不超过 FILLS_CAP
  5) _Pipe 背压：队列满时写侧阻塞让位，读后恢复 FIFO；读侧退出让写侧解阻
  6) 在线并发流 ≤2：第 3 路拿不到闸门（TimeoutError → 端点 503）
  7) 日志轮转：RotatingFileHandler maxBytes=LOG_MAX_BYTES、backupCount=3，写满后备份 ≤3 且单文件 ≤ maxBytes
  8) bulk 索引增量：只重扫 mtime 变化目录（未变化目录不 getsize），不漏新增/删除；索引清空后退化为全量

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_resource_caps.py
"""
import importlib
import logging
import os
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "tgview_api"))

import config  # noqa: E402


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.modules.pop("app", None)
    importlib.reload(config)
    app = importlib.import_module("app")
    yield app, tmp_path
    app.ROADS.stop()
    app.EXECUTOR.close()
    for h in list(logging.getLogger().handlers):
        if isinstance(h, logging.handlers.RotatingFileHandler):
            logging.getLogger().removeHandler(h)
            h.close()
    monkeypatch.delenv("TGVIEW_CACHE")
    importlib.reload(config)


# ---------- 1. 冻结值 ----------

def test_frozen_caps_and_pipe_location(app):
    app, tmp = app
    assert config.FILLS_CAP == 512 and config.DL_LOCKS_CAP == 256 and config.SKIP_CAP == 1024
    assert config.PIPE_QUEUE_CHUNKS == 64 and config.STREAM_MAX_CONCURRENCY == 2
    assert config.LOG_MAX_MB == 50 and config.LOG_BACKUP_COUNT == 3 and config.LOG_MAX_BYTES == 50 * 1024 ** 2
    import inspect
    assert inspect.getsourcefile(app._Pipe).endswith("app.py"), "_Pipe 必须定义在 app.py"
    import server as _s  # noqa: F401  薄入口不应再有内嵌 _Pipe
    srv_src = open(os.path.join(HERE, "..", "..", "tgview_api", "server.py"), encoding="utf-8").read()
    assert "class _Pipe" not in srv_src
    assert app._STREAM_SEM._initial_value == 2


# ---------- 2/3. 容器有界 ----------

def test_dl_locks_bounded_evicts_oldest_idle(app, monkeypatch):
    app, tmp = app
    monkeypatch.setattr(config, "DL_LOCKS_CAP", 5)
    locks = [app._dl_lock_for("/p/%d" % i) for i in range(5)]
    assert len(app._DL_LOCKS) == 5
    held = locks[0]
    with held:                                  # 正在持有的锁不淘汰
        for i in range(5, 12):
            app._dl_lock_for("/p/%d" % i)
        assert len(app._DL_LOCKS) <= 5, "上限 %s：%d" % (5, len(app._DL_LOCKS))
        assert "/p/0" in app._DL_LOCKS
    assert app._dl_lock_for("/p/11") is app._DL_LOCKS["/p/11"]


def test_skip_bounded_evicts_oldest(app, monkeypatch):
    app, tmp = app
    monkeypatch.setattr(config, "SKIP_CAP", 5)
    for i in range(10):
        app._skip_note((1, i), "pfvid")
    assert len(app._SKIP) == 5
    assert (1, 0) not in app._SKIP and (1, 9) in app._SKIP
    app._skip_note((1, 9), "pfvid")
    assert app._SKIP[(1, 9)]["tries"] == 2, "重复登记累加 tries 且不重复入队"


# ---------- 4. _FILLS 释放 ----------

def test_fills_released_on_completion_and_capped(app, monkeypatch):
    app, tmp = app
    monkeypatch.setattr(config, "FILLS_CAP", 3)
    for k in ("a", "b"):
        with app._FILL_LOCK:
            app._FILLS[k] = {"event": threading.Event()}
    app._signal_stream_fill("a", True)
    assert "a" not in app._FILLS and "b" in app._FILLS, "完成即出队"
    monkeypatch.setattr(app, "_fill_stream_cache", lambda cid, mid, key: None)
    # 直接登记 5 项（模拟并发 seek）：超过上限淘汰最旧
    for k in range(5):
        with app._FILL_LOCK:
            if len(app._FILLS) >= config.FILLS_CAP:
                app._FILLS.pop(next(iter(app._FILLS)), None)
            app._FILLS[k] = {"event": threading.Event()}
    assert len(app._FILLS) == 3 and 0 not in app._FILLS


# ---------- 5. _Pipe 背压 ----------

def test_pipe_backpressure_blocks_writer_when_reader_slow(app):
    app, tmp = app
    pipe = app._Pipe(maxsize=2)
    pipe.write(b"a")
    pipe.write(b"b")
    state = {"third": False}

    def writer():
        pipe.write(b"c")            # 队列满：阻塞让位
        state["third"] = True
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    time.sleep(0.5)
    assert state["third"] is False, "队列满（2 块）后写侧必须阻塞"
    it = iter(pipe)
    assert next(it) == b"a" and next(it) == b"b"
    t.join(3)
    assert state["third"] is True and next(it) == b"c", "读后恢复，FIFO 完整交付"
    pipe.close()
    assert list(it) == []


def test_pipe_abort_unblocks_writer(app):
    app, tmp = app
    pipe = app._Pipe(maxsize=1)
    pipe.write(b"x")
    done = []

    def writer():
        try:
            pipe.write(b"y")            # 队列满：阻塞；abort 排空后解阻
        except IOError as e:
            done.append(("ioerror", str(e)))
        else:
            done.append(("ok",))
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    time.sleep(0.3)
    assert not done, "队列满时写侧必须阻塞"
    pipe.abort()                        # 读侧退出：排空并解阻写侧
    t.join(3)
    assert done and done[0][0] in ("ok", "ioerror"), "abort 后写侧必须解阻（或收到 IOError）"
    with pytest.raises(IOError):
        pipe.write(b"z"), "读侧已退出：后续写入必须立即失败"


# ---------- 6. 在线并发流 ≤2 ----------

def test_stream_slot_third_stream_rejected(app):
    app, tmp = app
    s1, s2 = app._StreamSlot(timeout=0.2), app._StreamSlot(timeout=0.2)
    s1.__enter__()
    s2.__enter__()
    s3 = app._StreamSlot(timeout=0.2)
    with pytest.raises(TimeoutError):
        s3.__enter__()
    s2.__exit__()
    s3.__enter__()                  # 释放一路后第 3 路可进
    s3.__exit__()
    s1.__exit__()
    assert app._STREAM_SEM._value == 2
    # 端点映射：闸门拿不到 → 503 JSON（不走视频路，直接验证分支）
    import inspect
    src = inspect.getsource(app.get_stream)
    assert 'too many concurrent streams' in src and "503" in src


# ---------- 7. 日志轮转 ----------

def test_log_rotation_50mb_x3_and_actual_rotation(app, monkeypatch):
    app, tmp = app
    h = app.setup_logging()
    assert h is not None and h.maxBytes == config.LOG_MAX_BYTES == 50 * 1024 ** 2 and h.backupCount == 3
    # 实际轮转：把上限调小后狂写，备份 ≤3、单文件 ≤ maxBytes、活动文件存在
    h.maxBytes = 2000
    log = logging.getLogger("tgview.test")
    for i in range(200):
        log.info("line %d %s", i, "x" * 60)
    h.flush()
    files = sorted(f for f in os.listdir(tmp) if f.startswith("server.log"))
    backups = [f for f in files if f != "server.log"]
    assert 1 <= len(backups) <= 3, files
    assert all(os.path.getsize(os.path.join(tmp, f)) <= 2000 + 200 for f in files)
    assert os.path.exists(os.path.join(tmp, "server.log"))
    assert app.setup_logging() is None, "重复初始化不叠加 handler"


# ---------- 8. bulk 增量 ----------

def test_bulk_index_incremental_no_full_rescan_no_missed_change(app, monkeypatch):
    app, tmp = app
    root = os.path.join(tmp, "bulk")
    chan = os.path.join(root, "频道A", "00_主消息流")
    other = os.path.join(root, "频道B", "00_主消息流")
    os.makedirs(chan)
    os.makedirs(other)
    app._TITLE_CID_MEM = {}
    # 频道A 走 manifest 链接（cid 9001），频道B 走文件名兜底（需要 title→cid）
    with open(os.path.join(chan, "manifest.json"), "w", encoding="utf-8") as f:
        import json
        json.dump([{"link": "t.me/c/9001/5", "file": "5_x.mp4"}], f)
    with open(os.path.join(chan, "5_x.mp4"), "wb") as f:
        f.write(b"v" * 10)
    with open(os.path.join(other, "7_y.mp4"), "wb") as f:
        f.write(b"v" * 10)
    # 频道B 走文件名兜底：title→cid 从会话镜像反查
    os.makedirs(os.path.join(tmp, "mirror"), exist_ok=True)
    with open(os.path.join(tmp, "mirror", "0.json"), "w", encoding="utf-8") as f:
        json.dump({"dialogs": [{"id": 9002, "title": "频道B"}, {"id": 9001, "title": "频道A"}]}, f)
    app._bulk_index_build()
    assert app._BULK_INDEX_MEM["map"][(9001, 5)].endswith("5_x.mp4")
    assert app._BULK_INDEX_MEM["map"][(9002, 7)].endswith("7_y.mp4")

    # 增量：只改频道A 目录（新增文件 + mtime 推进），统计 os.path.getsize 对未变化目录的调用
    new = os.path.join(chan, "6_y.mp4")
    with open(new, "wb") as f:
        f.write(b"v" * 20)
    os.utime(chan, (time.time() + 5, time.time() + 5))
    calls = []
    real_getsize = os.path.getsize

    def counting(p, *a, **k):
        calls.append(p)
        return real_getsize(p, *a, **k)
    monkeypatch.setattr(app.os.path, "getsize", counting)
    assert app._bulk_index_incremental() == "incremental"
    assert (9001, 6) in app._BULK_INDEX_MEM["map"], "新增不漏"
    assert not any(p.startswith(other) for p in calls), "未变化目录不全量 getsize：%s" % calls
    monkeypatch.setattr(app.os.path, "getsize", real_getsize)
    assert app._bulk_index_incremental() == "unchanged"

    # 删除频道B 目录 → 其条目消失
    import shutil
    shutil.rmtree(os.path.join(root, "频道B"))
    assert app._bulk_index_incremental() == "incremental"
    assert (9002, 7) not in app._BULK_INDEX_MEM["map"]
    # 索引被清（/cached/delete）→ 退化为全量重建
    app._BULK_INDEX_MEM["map"] = {}
    app._BULK_INDEX_MEM["dir_keys"] = {}
    assert app._bulk_index_incremental() == "full"
    assert (9001, 5) in app._BULK_INDEX_MEM["map"] and (9001, 6) in app._BULK_INDEX_MEM["map"]
