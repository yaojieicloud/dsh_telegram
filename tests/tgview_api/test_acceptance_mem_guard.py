# -*- coding: utf-8 -*-
"""REQ-7 内存自保护验收用例（收集预期红：app.py 未实现；开发实现完成前运行会红，属预期）。

依据（阿垚缺口拍板 D6，2026-12-28）：
- REQ-7 F-5 / 验收标准 5：服务自盯 commit，超阈值（默认 6 GiB = 6×1024³，`MEM_COMMIT_LIMIT_GIB=6`，单位 GiB，可降）
  → DSH 弹窗告警（可见通知，含重新启动入口）+ 写 halt_reason.json {reason:"memory_limit", wait_seconds:0, ts}
  + 干净边界停（进度落盘）exit 87 → **不自动重启**（「别拿重启当内存手段」）；人工/通知卡「重新启动服务」启动后
  phase 恢复断点续跑（不重扫不重下）。
- 设计 REQ-7-1 §3.5 内存自保护 / §3.8 冻结表（MEM_COMMIT_LIMIT_GIB=6 GiB、EXIT_MEMORY_LIMIT=87）/ §4 不变量 8。

测试隔离说明：标记停的「退出动作」通过 ExitTrap（拦截 sys.exit / os._exit / os.execv / execve + 模块级 restart
函数）观测退出码，绝不真的杀掉或 exec 替换 pytest 进程；告警经 caplog 观测（DSH 通知走 logger + im，进程内只能
看到 logger 通道）；phase 恢复用同一临时目录的新执行器实例模拟「人工重新启动」。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

# 与仓库 test_executor.py 一致：tgview_api 目录平铺导入
TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402
import roads as tg_roads  # noqa: E402
import app as tg_app  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    ExitTrap, TgScenario, get_fastapi_app, patch_fake_telegram, wait_until,
)
from executor import QueueExecutor  # noqa: E402

GB = 1024 ** 3
MEM_LIMIT_ATTR = "MEM_COMMIT_LIMIT_GIB"   # §3.8 冻结名（单位 GiB）
EXIT_MEMORY_LIMIT = 87                    # §3.8 冻结退出码


def _install_fake_commit(monkeypatch, mem_holder: dict[str, int]) -> None:
    """在常见 commit 读取通道注入假内存值（psutil private/pagefile = Windows commit 语义），
    并兼容实现自带读数函数（CANDIDATES['commit_reader']）。阈值本身按冻结名 MEM_COMMIT_LIMIT_GIB（GiB）调低。"""
    import psutil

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
    for mod in (tg_app, tg_roads):
        for name in ("read_commit_bytes", "get_commit_bytes", "commit_bytes",
                     "current_commit_bytes", "get_commit_memory", "_commit_bytes"):
            if callable(getattr(mod, name, None)):
                monkeypatch.setattr(mod, name, lambda: mem_holder["commit"])


def _halt_reason_path(tmp_path: Path) -> Path:
    """halt_reason.json 冻结位于缓存目录（§3.3）；测试缓存目录 = tmp_path，优先取 config 冻结路径常量。"""
    p = getattr(tg_config, "HALT_REASON_JSON", None)
    if p and Path(str(p)).resolve() != Path(r"D:\dsh-tgview-cache\halt_reason.json").resolve():
        return Path(str(p))
    return tmp_path / "halt_reason.json"


def _seed_drain_queue(tmp_path: Path) -> None:
    """预置 queue.json drain 现场（phase 恢复依据），不触发真实重扫。"""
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


def _manual_restart_phase_resume_check(tmp_path: Path) -> None:
    """人工/按钮重新启动后的 phase 恢复验证：同一临时目录下用 executor 恢复，phase/cursor/head 不丢、不重扫。"""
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
        assert it["phase"] == "drain", f"重新启动后 phase 应保留 drain，实际 {it['phase']}"
        assert it["progress"]["heads"]["main"] == 50, "重新启动后 drain head 丢失（会触发重下/重扫）"
        assert it["progress"]["drain_pending"] == 1
    finally:
        ex.abort_for_test()
        loop.call_soon_threadsafe(loop.stop)
        th.join(2)


def test_mem_guard_below_threshold_takes_no_action(tmp_path, monkeypatch):
    # 覆盖：不变量8 正常边界（commit 低于阈值不动作）/ 验收标准5 前提
    """
    Given: 默认冻结阈值 MEM_COMMIT_LIMIT_GIB=6（GiB），假 commit 注入为 1.5 GiB（低于阈值），退出/重启动作已拦截计数
    When:  启动服务（含其内存自监控生命周期）并持续观察 ≥2 个采样周期
    Then:  无任何退出/标记停/自重启动作（trap.calls 为空），不写 halt_reason.json，服务正常响应 HTTP。
    """
    assert getattr(tg_config, MEM_LIMIT_ATTR, None) == 6, (
        f"config.{MEM_LIMIT_ATTR} 应为冻结默认值 6（GiB），实际 {getattr(tg_config, MEM_LIMIT_ATTR, None)!r}")
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    if hasattr(tg_config, "MEM_CHECK_INTERVAL_S"):
        monkeypatch.setattr(tg_config, "MEM_CHECK_INTERVAL_S", 0.2)
    mem_holder = {"commit": int(1.5 * GB)}
    _install_fake_commit(monkeypatch, mem_holder)
    app_obj = get_fastapi_app(tg_app)

    with ExitTrap(monkeypatch, modules=(tg_app, tg_roads)) as trap:
        with TestClient(app_obj) as client:
            r = client.get("/queue")
            assert r.status_code == 200
            time.sleep(2.0)

    assert trap.calls == [], f"commit=1.5 GiB（低于 6 GiB 阈值）却触发退出/重启动作：{trap.calls}"
    assert not _halt_reason_path(tmp_path).exists(), "低于阈值却写了 halt_reason.json"


def test_mem_guard_above_threshold_alerts_marks_halt_exit87_never_auto_restart_then_phase_resumes(
        tmp_path, monkeypatch, caplog):
    # 覆盖：不变量8（D6：commit > 阈值 → 弹窗告警 + halt_reason.json memory_limit + 干净停 exit 87 + 绝不自动重启；
    #        人工/按钮重新启动后 phase 恢复不重扫不重下）/ 验收标准5 / F-5
    """
    Given: 队列预置 drain 阶段现场；阈值按冻结名 MEM_COMMIT_LIMIT_GIB 临时调低为 0.2（GiB，验收标准 5 允许临时调低）；
           假 commit 注入 0.5 GiB（高于调低后阈值）
    When:  启动服务并观察多个采样周期
    Then:  1) 发出可见告警（logger 通道 WARNING+ 提到内存/memory_limit）；
           2) 写 halt_reason.json：reason="memory_limit"、wait_seconds=0、ts 为数值时间戳；
           3) 干净停：退出码恰为 87（sys.exit(87) / os._exit(87)），且**绝不**自动重启——
              无 execv/execve、无 restart 函数调用、无非 87 退出码；高内存持续期间动作有界（不循环连发）；
           4) 人工重新启动（同目录新执行器）后 phase=drain 保留、head/drain_pending 不丢、pager 不被调用（不重扫）。
    """
    assert getattr(tg_config, MEM_LIMIT_ATTR, None) == 6
    monkeypatch.setattr(tg_config, MEM_LIMIT_ATTR, 0.2)   # 单位 GiB（旧版误 patch 成字节数，已修正）
    _seed_drain_queue(tmp_path)

    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    if hasattr(tg_config, "MEM_CHECK_INTERVAL_S"):
        monkeypatch.setattr(tg_config, "MEM_CHECK_INTERVAL_S", 0.2)
    mem_holder = {"commit": int(0.5 * GB)}
    _install_fake_commit(monkeypatch, mem_holder)
    app_obj = get_fastapi_app(tg_app)

    caplog.set_level("WARNING")
    with ExitTrap(monkeypatch, modules=(tg_app, tg_roads)) as trap:
        with TestClient(app_obj) as client:
            wait_until(lambda: bool(trap.calls), timeout=10, poll=0.2,
                       what="commit 超阈值后触发标记停退出")
            # 持续高内存：再观察 2s，动作必须保持有界（不自动重启、不连发退出）
            time.sleep(2.0)

    # 3) 干净停 exit 87，且绝不自动重启
    assert trap.exit_codes and all(c == EXIT_MEMORY_LIMIT for c in trap.exit_codes), (
        f"内存标记停退出码应全部为 {EXIT_MEMORY_LIMIT}，实际调用账本：{trap.calls}")
    assert trap.restart_calls == [], (
        f"D6 禁止内存超阈值自动重启：检测到 exec/restart/非 87 退出动作 {trap.restart_calls}（全部账本 {trap.calls}）")
    assert len(trap.calls) <= 3, f"高内存持续期间标记停动作连发（应一次干净停）：{trap.calls}"

    # 2) halt_reason.json 冻结 schema
    hr_path = _halt_reason_path(tmp_path)
    assert hr_path.exists(), f"内存标记停未写 halt_reason.json（期望路径 {hr_path}）"
    hr = json.loads(hr_path.read_text(encoding="utf-8"))
    assert hr.get("reason") == "memory_limit", f"halt_reason.reason 应为 memory_limit：{hr}"
    assert hr.get("wait_seconds") == 0, f"内存标记停 wait_seconds 应为 0：{hr}"
    assert isinstance(hr.get("ts"), (int, float)), f"halt_reason.ts 应为 Unix 秒数值：{hr}"

    # 1) 可见告警（DSH 通知 logger 通道）
    alerts = [r for r in caplog.records if r.levelno >= 30
              and ("内存" in r.getMessage() or "memory" in r.getMessage().lower())]
    assert alerts, (
        "内存超阈值未发出可见告警（logger WARNING/ERROR 中无内存/memory 字样）："
        f"{[r.getMessage() for r in caplog.records[-10:]]}")

    # 4) 人工/按钮重新启动后 phase 恢复（不重扫不重下）
    _manual_restart_phase_resume_check(tmp_path)
