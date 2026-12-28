# -*- coding: utf-8 -*-
"""test_config.py — config 模块常量冻结断言（REQ-7-1-1 §4）。

断言清单：
  1) §3.8 冻结表 16 个常量名与默认值逐一相等（含单位：MEM_COMMIT_LIMIT_GIB 以 GiB 计）
  2) 派生值（字节阈值 / 日志字节上限）按冻结公式推出
  3) 标记退出码 86/87 冻结；路径常量全部落在缓存目录
  4) gentle_cache.py 已物理删除，运行时代码零引用
  5) server.py 不再散落定义 PORT / SKILL_SESSION / CACHE（单源读取）

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest tests/tgview_api/test_config.py
"""
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
TGVIEW_DIR = os.path.join(ROOT, "tgview_api")
sys.path.insert(0, TGVIEW_DIR)

import config  # noqa: E402


FROZEN = {
    "VIDEO_PARTS": 4,
    "BROWSE_INFLIGHT": 1,
    "STALE_CHECK_TIMEOUT_S": 15,
    "RECONNECT_BACKOFF": (5, 10, 30, 60),
    "MEM_COMMIT_LIMIT_GIB": 6,
    "WATCHDOG_MAX_RESTARTS": 3,
    "WATCHDOG_WINDOW_MIN": 30,
    "WATCHDOG_429_MAX_CONSECUTIVE": 10,
    "LOG_MAX_MB": 50,
    "LOG_BACKUP_COUNT": 3,
    "PIPE_QUEUE_CHUNKS": 64,
    "FILLS_CAP": 512,
    "DL_LOCKS_CAP": 256,
    "SKIP_CAP": 1024,
    "STREAM_MAX_CONCURRENCY": 2,
    "WATCHDOG_429_RETRY_MARGIN_S": 5,
}


def test_frozen_constants_names_and_values():
    for name, value in FROZEN.items():
        assert hasattr(config, name), "缺冻结常量 %s" % name
        assert getattr(config, name) == value, "%s=%r 应为 %r" % (name, getattr(config, name), value)


def test_frozen_constant_types():
    assert isinstance(config.RECONNECT_BACKOFF, tuple)
    assert list(config.RECONNECT_BACKOFF) == sorted(config.RECONNECT_BACKOFF), "退避序列须递增"
    assert config.RECONNECT_BACKOFF[-1] == 60, "末项封顶 60s"
    for name in ("VIDEO_PARTS", "BROWSE_INFLIGHT", "STALE_CHECK_TIMEOUT_S", "MEM_COMMIT_LIMIT_GIB",
                 "WATCHDOG_MAX_RESTARTS", "WATCHDOG_WINDOW_MIN", "WATCHDOG_429_MAX_CONSECUTIVE",
                 "LOG_MAX_MB", "LOG_BACKUP_COUNT", "PIPE_QUEUE_CHUNKS", "FILLS_CAP",
                 "DL_LOCKS_CAP", "SKIP_CAP", "STREAM_MAX_CONCURRENCY", "WATCHDOG_429_RETRY_MARGIN_S"):
        assert isinstance(getattr(config, name), int), "%s 应为 int" % name


def test_derived_values_follow_frozen_formulas():
    # 6 GiB = 6×1024³ 字节（单位 GiB，不是 6e9）
    assert config.MEM_COMMIT_LIMIT_BYTES == 6 * 1024 ** 3 == 6442450944
    assert config.MEM_COMMIT_LIMIT_BYTES == config.MEM_COMMIT_LIMIT_GIB * 1024 ** 3
    # 日志：50 MB 按二进制 50×1024² 字节
    assert config.LOG_MAX_BYTES == 50 * 1024 ** 2 == 52428800


def test_exit_codes_and_marker_paths_frozen():
    assert config.EXIT_RATE_LIMIT_429 == 86
    assert config.EXIT_MEMORY_LIMIT == 87
    assert os.path.basename(config.PID_FILE) == "server.pid"
    assert os.path.basename(config.HALT_REASON_JSON) == "halt_reason.json"
    for p in (config.PID_FILE, config.HALT_REASON_JSON, config.LOG_FILE):
        assert p.startswith(config.CACHE), p


def test_cache_dir_honors_env_override(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    cfg2 = importlib.reload(config)
    try:
        assert cfg2.CACHE == os.path.abspath(str(tmp_path))
        assert cfg2.PID_FILE.startswith(str(tmp_path))
    finally:
        monkeypatch.delenv("TGVIEW_CACHE")
        importlib.reload(config)


def test_gentle_cache_deleted_and_no_runtime_references():
    assert not os.path.exists(os.path.join(TGVIEW_DIR, "gentle_cache.py"))
    offenders = []
    for fn in os.listdir(TGVIEW_DIR):
        if not fn.endswith(".py"):
            continue
        with open(os.path.join(TGVIEW_DIR, fn), encoding="utf-8") as f:
            if "gentle_cache" in f.read():
                offenders.append(fn)
    assert not offenders, "运行时代码仍引用 gentle_cache：%s" % offenders


def test_server_reads_constants_from_config_single_source():
    src = open(os.path.join(TGVIEW_DIR, "server.py"), encoding="utf-8").read()
    assert re.search(r"^from config import ", src, re.M), "server.py 须从 config 单源读取"
    for name in ("PORT", "SKILL_SESSION", "DEFAULT_CACHE"):
        assert not re.search(r"^%s\s*=" % name, src, re.M), "server.py 仍散落定义 %s" % name
    assert not re.search(r"^CACHE\s*=\s*os\.path", src, re.M), "server.py 仍自行拼 CACHE"
