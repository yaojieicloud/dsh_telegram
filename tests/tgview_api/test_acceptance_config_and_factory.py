# -*- coding: utf-8 -*-
"""REQ-7 常量配置与连接工厂验收用例（收集预期红：roads.py / app.py 未实现；开发实现完成前运行会红，属预期）。

依据：REQ-7 §4（量化约束）、F-1（3 连接 + 工厂唯一造连 + 第 4 保险丝）、设计 REQ-7-1 §3.8 符号与配置冻结表
（阿垚缺口拍板 D8(c)：常量名与默认值冻结，验收直接按冻结名断言）、§4 不变量 1（缺口拍板 D3：第 4 保险丝 =
拒第 4 槽 + 大声告警 + 停**该槽那一路**，其余两路照跑，**不整进程停**）、任务单 K1 §1（config 集中常量清单）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402  # 未实现时收集期 ModuleNotFoundError = 预期红
import roads as tg_roads  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    CANDIDATES, ExitTrap, TgScenario, build_factory, patch_fake_telegram,
)

# §3.8 冻结表（常量名 → 冻结默认值），单源照抄；改动需走变更流程
FROZEN_CONFIG = {
    "VIDEO_PARTS": 4,
    "BROWSE_INFLIGHT": 1,
    "STALE_CHECK_TIMEOUT_S": 15,
    "RECONNECT_BACKOFF": (5, 10, 30, 60),
    "MEM_COMMIT_LIMIT_GIB": 6,          # 单位 GiB（默认 6×1024³ 字节触发，阈值可降）
    "WATCHDOG_MAX_RESTARTS": 3,
    "WATCHDOG_WINDOW_MIN": 30,
    "WATCHDOG_429_MAX_CONSECUTIVE": 10,
    "LOG_MAX_MB": 50,                   # 单位 MB（二进制 50×1024² 字节）
    "LOG_BACKUP_COUNT": 3,
    "PIPE_QUEUE_CHUNKS": 64,
    "FILLS_CAP": 512,
    "DL_LOCKS_CAP": 256,
    "SKIP_CAP": 1024,
    "STREAM_MAX_CONCURRENCY": 2,        # 在线同时播放并发流上限（语义常量，§3.8 英文名已冻结）
    "WATCHDOG_429_RETRY_MARGIN_S": 5,   # 看门狗 429 标记停后自动拉起前的额外余量秒数
}


def test_config_exposes_all_frozen_limits():
    # 覆盖：REQ-7 §4 量化约束 / F-6 资源收口上限 / K1 §1 常量集中 / D8(c) 冻结名
    """
    Given: tgview_api/config.py 已实现
    When:  按设计 §3.8 冻结表逐名读取常量
    Then:  每个冻结名存在且默认值一致（含单位：MEM_COMMIT_LIMIT_GIB 为 GiB=6，LOG_MAX_MB 为 MB=50，
           STREAM_MAX_CONCURRENCY=2 在线并发流上限，WATCHDOG_429_RETRY_MARGIN_S=5）。
    """
    missing = [n for n in FROZEN_CONFIG if not hasattr(tg_config, n)]
    assert not missing, f"config.py 缺少 §3.8 冻结常量：{missing}"
    for name, want in FROZEN_CONFIG.items():
        got = getattr(tg_config, name)
        if isinstance(want, tuple):
            assert tuple(got) == want, f"config.{name} 应为 {want}，实际 {got!r}"
        else:
            assert got == want and isinstance(got, int) and not isinstance(got, bool), (
                f"config.{name} 应为 {want}（int），实际 {got!r}")
    # 派生单位口径：6 GiB 字节阈值 / 50 MB 字节上限（允许实现提供派生常量，若提供则必须按冻结单位换算）
    if hasattr(tg_config, "MEM_COMMIT_LIMIT_BYTES"):
        assert tg_config.MEM_COMMIT_LIMIT_BYTES == 6 * 1024 ** 3, "内存阈值派生字节值应为 6×1024³"
    if hasattr(tg_config, "LOG_MAX_BYTES"):
        assert tg_config.LOG_MAX_BYTES == 50 * 1024 ** 2, "日志上限派生字节值应为 50×1024²"


def test_factory_creates_three_slots_and_reuses_singletons(tmp_path, monkeypatch):
    # 覆盖：不变量1 正常面 / F-1（每路一条且仅一条单例连接）/ 验收标准1（连接数=3）
    """
    Given: 连接工厂 ConnectionFactory（底层 telethon 建连已替换为假客户端工厂并计数）
    When:  依次为图片文本、视频、浏览三路 get_client，随后每路再重复获取 2 次
    Then:  底层假客户端实例化总数恰好 = 3（不是每次获取新建一条）；同路重复获取返回同一单例对象。
    """
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    adapter = build_factory(tg_roads, monkeypatch)
    assert type(adapter.obj).__name__ == "ConnectionFactory", (
        f"连接工厂类名冻结为 ConnectionFactory（§3.8），实际 {type(adapter.obj).__name__}")

    got = {slot: adapter.get(slot) for slot in ("imgtxt", "video", "browse")}
    assert all(g is not None for g in got.values()), "三条路获取到的连接均不得为 None"
    assert len(scenario.clients_created) == 3, (
        f"建满 3 路后底层客户端实例数应为 3，实际 {len(scenario.clients_created)}")
    assert len({id(g) for g in got.values()}) == 3, "三条路应各自持有不同单例连接"

    for slot in ("imgtxt", "video", "browse"):
        again = adapter.get(slot)
        assert again is got[slot], f"同路重复获取应返回同一单例（槽 {slot} 返回了不同对象）"
    assert len(scenario.clients_created) == 3, "同路重复获取不应新建第 4 条连接（须单例复用）"


def test_fourth_connection_rejected_alerts_and_halts_only_that_road(tmp_path, monkeypatch, caplog):
    # 覆盖：不变量1（D3：第 4 保险丝 = 拒第 4 槽 + 大声告警 + 停该槽那一路；其余两路照跑，不整进程停）/
    #        验收标准1 / F-1（绝不允许第 4 个）
    """
    Given: 工厂已按 imgtxt/video/browse 占满 3 个槽（底层假客户端 = 3），三路单例引用已持有
    When:  请求第 4 条连接（未知槽 "__fourth__"）；随后（若工厂暴露同槽重建入口）对仍存活的 video 槽重复造新
    Then:  1) 第 4 槽请求显式拒绝（抛异常）且不新建底层连接（clients_created 恒 = 3）；
           2) 大声告警：logger WARNING+ 出现第 4 连接/保险丝告警；
           3) **进程未退出**（无 sys.exit / os._exit / exec / 自杀信号）；
           4) 其余两路 get_client 仍返回原单例对象且可用；被拒的「该槽那一路」标 halted（若工厂/模块暴露路状态）。
    """
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    adapter = build_factory(tg_roads, monkeypatch)
    singles = {slot: adapter.get(slot) for slot in ("imgtxt", "video", "browse")}
    assert len(scenario.clients_created) == 3

    caplog.set_level("WARNING")
    with ExitTrap(monkeypatch, modules=(tg_roads,)) as trap:
        # 1) 未知槽一律拒绝且不新建底层连接（§4 不变量 1）
        with pytest.raises(Exception) as ei:
            adapter.get("__fourth__")
        assert len(scenario.clients_created) == 3, (
            f"第 4 槽请求泄漏了底层新客户端：共 {len(scenario.clients_created)} 个（异常 {ei.value!r}）")

        # 同槽重复造新（第 4 个活连接的另一来源）：若工厂暴露重建入口，在旧 client 仍活时触发
        rebuild = None
        for name in CANDIDATES["factory_rebuild"]:
            fn = getattr(adapter.obj, name, None)
            if callable(fn):
                rebuild = fn
                break
        if rebuild is not None:
            try:
                rebuild("video")
            except Exception:
                pass  # 拒绝以异常形式表现即符合「拒绝」；关键是下面「无新连接 + 进程未退出」
            assert len(scenario.clients_created) == 3, (
                f"同槽仍活时重复造新泄漏了第 4 条活连接：共 {len(scenario.clients_created)} 个")

    # 3) 不整进程停
    assert trap.calls == [], f"D3：第 4 连接保险丝不得停整个进程，却观测到退出/重启动作：{trap.calls}"

    # 2) 大声告警（日志/通知通道之一：logger）
    fuse_logs = [r for r in caplog.records if r.levelno >= 30 and any(
        k in r.getMessage() for k in ("第 4", "第四", "保险丝", "fuse", "fourth"))]
    assert fuse_logs, (
        "第 4 连接保险丝未大声告警（logger WARNING/ERROR 无第 4 连接/保险丝字样）："
        f"{[r.getMessage() for r in caplog.records[-10:]]}")

    # 4) 其余两路照跑：get_client 仍返回原单例且可用
    for slot in ("imgtxt", "browse"):
        again = adapter.get(slot)
        assert again is singles[slot], f"保险丝触发后 {slot} 槽单例被替换/丢失（其余两路应照跑）"
        assert again.is_connected(), f"保险丝触发后 {slot} 槽连接不可用（其余两路应照跑）"
    assert len(scenario.clients_created) == 3

    # 4b) 该槽那一路标 halted（若工厂/模块暴露路状态查询；状态口径 = §3.4 /queue.roads.* 枚举 halted）
    states_fn = None
    for name in ("states", "road_states", "roads_state", "status"):
        for owner in (adapter.obj, tg_roads):
            fn = getattr(owner, name, None)
            if callable(fn):
                states_fn = fn
                break
        if states_fn:
            break
    if states_fn is not None:
        st = states_fn()
        txt = str(st).lower()
        assert "halted" in txt, f"第 4 保险丝触发后未见任何路标 halted（roads.* 枚举应含 halted）：{st}"


def test_factory_switches_same_session_file_reuse(tmp_path, monkeypatch):
    # 覆盖：REQ-7 §4 兼容性（session.txt 仅复用会话文件）/ 不变量1 上下文
    """
    Given: 连接工厂使用假客户端与指定 session 文件
    When:  创建 3 路连接
    Then:  全程未读取真实用户 session 文件路径之外产生真实网络连接，底层假 client 均为内存对象。
    """
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    adapter = build_factory(tg_roads, monkeypatch)
    for slot in ("browse", "imgtxt", "video"):
        adapter.get(slot)
    assert len(scenario.clients_created) == 3
    # 所有假客户端 connect 不访问外部网络（FakeTelegramClient.connect 只记录调用）
    assert scenario.session_file.read_text(encoding="utf-8") != ""  # 临时假 session 可读
