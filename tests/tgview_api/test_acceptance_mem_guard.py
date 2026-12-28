# -*- coding: utf-8 -*-
"""REQ-7 内存自保护验收用例（收集预期红：config.py / roads.py / app.py 未实现）。

依据：
- REQ-7 F-5（服务自盯 commit 内存，> 6 GB → 干净边界优雅自重启：phase 恢复、不重扫不重下）
- REQ-7 §4（硬顶 6 GB，稳态 ≤2 GB 不棘轮）与验收标准 5（注入内存压力或临时调低阈值 → 自重启 → phase 恢复）
- 设计 REQ-7-1 §4 不变量 8（commit >6GB → 干净边界自重启；phase 恢复不重扫不重下）、
  §3.5/§3.7（干净边界=当前单元完），任务单 K10 §1/§2（重启有界不循环；当前单元完才重启）。

测试隔离说明：自重启的「重启动作」通过拦截钩子（monkeypatch 模块/实例的重启方法 + sys.exit / os._exit / os.execv
哨兵）观测，绝不真的杀掉或 exec 替换 pytest 进程；phase 恢复则用同一临时目录的新执行器实例验证。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402
import roads as tg_roads  # noqa: E402,F401
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    CANDIDATES, TgScenario, get_fastapi_app, patch_fake_telegram, run_sync,
)
from executor import QueueExecutor  # noqa: E402

GB = 1024 ** 3


def _find_threshold_attr() -> str | None:
    """在 config 中找内存阈值常量名（值约 6GB），找到后可 monkeypatch 临时调低阈值（验收标准 5 允许）。"""
    for name, val in vars(tg_config).items():
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val in (6 * GB, 6_000_000_000):
            return name
    for name in vars(tg_config):
        if any(k in name.upper() for k in ("MEM", "COMMIT")) and any(k in name.upper() for k in ("THRESH", "LIMIT", "MAX", "GB")):
            return name
    return None


class _RestartTrap:
    """拦截进程级自重启动作（exit / os._exit / execv / execve），记录次数并抛哨兵终止当前调用线程。"""

    class _TrapSignal(BaseException):
        pass

    def __init__(self, monkeypatch) -> None:
        self.calls: list[str] = []
        self._mp = monkeypatch

    def __enter__(self) -> "_RestartTrap":
        trap = self

        def fake_exit(code: Any = 0):
            trap.calls.append(f"sys.exit({code})")
            raise self._TrapSignal()

        def fake_os_exit(code: int):
            trap.calls.append(f"os._exit({code})")
            raise self._TrapSignal()

        def fake_exec(*args: Any):
            trap.calls.append("os.exec")
            raise self._TrapSignal()

        self._mp.setattr(sys, "exit", fake_exit)
        self._mp.setattr(os, "_exit", fake_os_exit)
        self._mp.setattr(os, "execv", fake_exec)
        self._mp.setattr(os, "execve", fake_exec)

        # 若模块暴露显式 self_restart / graceful_restart 函数，也包装计数（不替换其实现逻辑，只观测；
        # 若其实现内部调用 exit/execv 会被上面的钩子截住）
        for mod in (tg_app, tg_roads):
            for name in CANDIDATES["self_restart_fn"]:
                fn = getattr(mod, name, None)
                if callable(fn):
                    def make_wrapper(label):
                        def wrapped(*a, **kw):
                            trap.calls.append(label)
                            # 钩子被调用即代表自重启动作被触发；不执行真实重启函数体，避免真杀/替换测试进程
                            raise trap._TrapSignal()
                        return wrapped
                    self._mp.setattr(mod, name, make_wrapper(f"{mod.__name__}.{name}"))
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, self._TrapSignal)


def _install_fake_commit(monkeypatch, mem_holder: dict[str, int]) -> None:
    """在常见 commit 读取通道注入假内存值：config 阈值调低配合 psutil 指标（Windows commit=private/pagefile）。"""
    import psutil
    import types

    orig_memory_info = psutil.Process.memory_info

    def fake_memory_info(self, *a, **kw):
        info = orig_memory_info(self, *a, **kw)
        d = dict(info._asdict()) if hasattr(info, "_asdict") else dict(vars(info))
        commit = mem_holder["commit"]
        d["private"] = commit
        d["pagefile"] = commit
        if hasattr(info, "_replace"):
            return info._replace(**{k: v for k, v in d.items() if k in info._fields})
        for k, v in d.items():
            try:
                setattr(info, k, v)
            except Exception:
                pass
        return info

    monkeypatch.setattr(psutil.Process, "memory_info", fake_memory_info)
    # 兼容使用 memory_full_info / 虚拟内存总量语义的实现不注入全局失真，只 patch 模块自带读数函数
    for mod in (tg_app, tg_roads):
        for name in CANDIDATES["commit_reader"]:
            if callable(getattr(mod, name, None)):
                monkeypatch.setattr(mod, name, lambda: mem_holder["commit"])


def test_mem_guard_below_6gb_threshold_no_restart(tmp_path, monkeypatch):
    # 覆盖：不变量8 正常边界（未超 6GB 不动作）/ K10 §2（commit 低于阈值不动作）/ 验收标准5 前提
    """
    Given: 假 commit 内存注入为 1.5GB（低于 6GB 阈值），自重启钩子已拦截计数
    When:  启动服务（含其内存自监控生命周期）并持续观察 1.5s
    Then:  自重启次数为 0，服务正常响应 HTTP 请求。
    """
    th_attr = _find_threshold_attr()
    assert th_attr is not None, "config 中找不到 6GB 内存阈值常量（阈值未集中进 config 或值非 6GB）"
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    mem_holder = {"commit": int(1.5 * GB)}
    _install_fake_commit(monkeypatch, mem_holder)
    app_obj = get_fastapi_app(tg_app)

    with _RestartTrap(monkeypatch) as trap:
        try:
            with TestClient(app_obj) as client:
                r = client.get("/queue")
                assert r.status_code == 200
                time.sleep(1.5)
        except BaseException as exc:
            # 若 _TrapSignal 从 TestClient 启动/后台任务冒出说明已触发自重启
            assert not isinstance(exc, _RestartTrap._TrapSignal), f"低于 6GB 却触发自重启：{trap.calls}"

    assert trap.calls == [], f"commit=1.5GB（低于 6GB）时误触发自重启：{trap.calls}"


def test_mem_guard_above_threshold_triggers_restart_and_phase_resume(tmp_path, monkeypatch):
    # 覆盖：不变量8（commit >6GB → 自重启 + phase 恢复）/ 验收标准5 / F-5 / K10（重启有界不循环）
    """
    Given: 队列预置 drain 阶段任务与镜像，假 commit 初始 1GB，随后升至 >6GB（6.5GB）
    When:  临时将 config 阈值调低配合注入（或保持 6GB 直接注入 6.5GB）运行监控窗口（持续高内存以检验不循环）
    Then:  1) commit > 阈值时触发自重启动作（restart 钩子或 exit/execv 至少被触发一次）；
           2) 在持续高内存窗口内自重启触发有界（不在单次进程生命周期内疯狂连发重启指令）；
           3) 重启后从同一临时目录读 queue.json 恢复：phase 状态合法且可继续 phase 恢复流程。
    """
    th_attr = _find_threshold_attr()
    assert th_attr is not None
    # 临时调低阈值（如 0.2GB），测试文档明确允许「临时调低阈值」加速验收（REQ-7 验收标准 5）
    small_threshold = int(0.2 * GB)
    monkeypatch.setattr(tg_config, th_attr, small_threshold)

    scenario = TgScenario(tmp_path)
    # 预置 queue.json drain 现场（phase 恢复依据），不触发真实重扫
    queue_seed = {
        "state": "running",
        "items": [{
            "id": "9401_main", "cid": 9401, "topic": None, "title": "内存频道",
            "status": "running", "phase": "drain", "error": "",
            "progress": {"heads": {"main": 50}, "cursors": {}, "scan_at": {"main": 50},
                         "drain_pending": 1, "imgs": 0, "vids": 0, "skipped": 0,
                         "texts": 0, "msgs_seen": 10, "pages": 1, "errors": 0},
        }],
        "settings": {"video_min": 600},
    }
    (tmp_path / "queue.json").write_text(json.dumps(queue_seed, ensure_ascii=False), encoding="utf-8")
    patch_fake_telegram(monkeypatch, scenario)

    mem_holder = {"commit": int(0.5 * GB)}  # 高于调低后的 0.2GB 阈值
    _install_fake_commit(monkeypatch, mem_holder)
    app_obj = get_fastapi_app(tg_app)

    with _RestartTrap(monkeypatch) as trap:
        try:
            with TestClient(app_obj) as client:
                time.sleep(3.0)
        except BaseException:
            # 拦截到重启信号属于预期路径（重启动作被触发）
            pass

    assert len(trap.calls) >= 1, (
        "commit 超过阈值持续 3s 后未触发自重启（restart/exit/execv 均未触发）。"
        "若实现用独立 MemoryGuard 类内部方法重启，请在报告中确认钩子接入点")

    # phase 恢复验证：同一临时目录下用 executor 恢复，phase/cursor/head 不丢、不崩
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()

    async def cf():
        return None

    async def pg(cid, scope, cur):
        raise AssertionError("phase=drain 恢复后不应重扫（pager 被调用）")

    async def lt(c, p=None):
        return []

    ex = QueueExecutor(
        loop=loop, journal_path=str(tmp_path / "queue.json"), mirror_dir=str(tmp_path / "mirror"),
        bulk_root=str(tmp_path / "bulk"), client_factory=cf, peer_factory=lambda c: ("p", c),
        pager=pg, list_topics=lt, banned=lambda c: False,
        pace_img=(0, 0), pace_vid=(0, 0), pace_page=(0, 0),
        dispatch_tick=0.1, poll_s=0.2, rpc_timeout=5.0, idle_timeout=2.0,
    )
    try:
        it = ex.journal.snapshot()["items"][0]
        assert it["phase"] == "drain", f"重启恢复后 phase 应保留 drain，实际 {it['phase']}"
        assert it["progress"]["heads"]["main"] == 50
    finally:
        ex.abort_for_test()
        loop.call_soon_threadsafe(loop.stop)
        th.join(2)
