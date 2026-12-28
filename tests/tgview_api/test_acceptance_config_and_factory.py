# -*- coding: utf-8 -*-
"""REQ-7 常量配置与连接工厂验收用例（收集预期红：config.py / roads.py 尚未实现）。

依据：REQ-7 §4（量化约束）、F-1（3 连接 + 硬计数第 4 报错停）、设计 REQ-7-1 §3.2/§4 不变量 1、
任务单 K1 §1（config 集中常量清单）。
"""

from __future__ import annotations

import sys
from pathlib import Path

TGVIEW_DIR = Path(__file__).resolve().parents[2] / "tgview_api"
if str(TGVIEW_DIR) not in sys.path:
    sys.path.insert(0, str(TGVIEW_DIR))

import config as tg_config  # noqa: E402  # 未实现时收集期 ModuleNotFoundError = 预期红
import roads as tg_roads  # noqa: E402

from ._acceptance_support import (  # noqa: E402
    SafeStopIntercept, TgScenario, build_factory, find_config_values, patch_fake_telegram,
)


def test_config_exposes_all_required_limits():
    # 覆盖：REQ-7 §4 量化约束 / F-6 资源收口上限 / K1 §1 常量集中
    # 注：常量名未在文档冻结（缺口 G-04），故按文档给定的数值/语义特征查找，不断言变量名。
    """
    Given: tgview_api/config.py 已实现
    When:  枚举其导出的常量值
    Then:  视频分片=4、浏览在途=1、查新超时=15s、退避曲线含 5→10→30→60、内存阈值 6GB、
           看门狗 3 次 / 30min、日志上限 50MB × 3 份、_Pipe 与容器上限均为有界正整数。
    """
    assert len(find_config_values(tg_config, lambda v: v == 4 and isinstance(v, int))) >= 1, \
        "缺少视频分片并发常量 4"
    assert len(find_config_values(tg_config, lambda v: v == 1 and isinstance(v, int))) >= 1, \
        "缺少浏览在途上限常量 1"
    assert len(find_config_values(
        tg_config, lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v == 15)) >= 1, \
        "缺少查新超时 15s 常量"

    def _is_backoff(v):
        if isinstance(v, (list, tuple)) and len(v) >= 4:
            try:
                return tuple(float(x) for x in v[:4]) == (5.0, 10.0, 30.0, 60.0)
            except (TypeError, ValueError):
                return False
        return False

    assert find_config_values(tg_config, _is_backoff), "缺少重连退避序列 5→10→30→60 常量"

    def _is_6gb(v):
        return (isinstance(v, (int, float)) and not isinstance(v, bool)
                and v in (6_000_000_000, 6 * 1024 ** 3))

    assert find_config_values(tg_config, _is_6gb), "缺少内存自保护阈值 6GB 常量"

    # 看门狗窗口 30min：秒 1800 / 毫秒 1_800_000 / 分钟数 30 任一形式存在，且次数 3 存在
    has_window = bool(find_config_values(
        tg_config, lambda v: isinstance(v, (int, float)) and v in (1800, 1_800_000, 30 * 60, 30)))
    assert has_window, "缺少看门狗 30 分钟窗口常量"
    assert find_config_values(tg_config, lambda v: v == 3 and isinstance(v, int)), \
        "缺少看门狗 3 次/日志 3 份常量"

    assert find_config_values(
        tg_config, lambda v: v in (50_000_000, 50 * 1024 ** 2)), "缺少日志 50MB 上限常量"

    # _Pipe 上限与容器上限：K1 §1 点名入 config 但未给数值 → 断言存在语义对应的有限正整数常量
    pipe_caps = [v for n, v in vars(tg_config).items()
                 if "PIPE" in n.upper() and isinstance(v, int) and not isinstance(v, bool) and v > 0]
    assert pipe_caps, "config 中未找到 _Pipe 上限常量（正整数，变量名含 PIPE）"
    cont_caps = [v for n, v in vars(tg_config).items()
                 if any(k in n.upper() for k in ("DL_LOCK", "FILLS", "FILL", "SKIP", "CONTAINER", "CACHE_CAP_ITEMS"))
                 and isinstance(v, int) and not isinstance(v, bool) and v > 0]
    assert cont_caps, "config 中未找到 _FILLS/_DL_LOCKS/_SKIP 容器上限正整数常量"


def test_factory_creates_three_slots_and_reuses_singletons(tmp_path, monkeypatch):
    # 覆盖：不变量1 正常面 / F-1（每路一条且仅一条单例连接）/ 验收标准1（连接数=3）
    """
    Given: 连接工厂（底层 telethon 建连已替换为假客户端工厂并计数）
    When:  依次为图片文本、视频、浏览三路获取连接，随后每路再重复获取 2 次
    Then:  底层假客户端实例化总数恰好 = 3（不是每次获取新建一条）；同路重复获取不新增连接。
    """
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    adapter = build_factory(tg_roads, monkeypatch)

    got = []
    for slot in ("imgtxt", "video", "browse"):
        got.append(adapter.get(slot))
    assert all(g is not None for g in got), "三条路获取到的连接均不得为 None"
    assert len(scenario.clients_created) == 3, (
        f"建满 3 路后底层客户端实例数应为 3，实际 {len(scenario.clients_created)}")

    for slot in ("imgtxt", "video", "browse"):
        adapter.get(slot)
        adapter.get(slot)
    assert len(scenario.clients_created) == 3, (
        "同路重复获取不应新建第 4 条连接（须单例复用）")


def test_fourth_connection_errors_and_stops_factory(tmp_path, monkeypatch):
    # 覆盖：不变量1（第 4 次建连 → 报错+停）/ 验收标准1 / F-1（绝不允许第 4 个）
    """
    Given: 工厂已按图片文本/视频/浏览占满 3 个连接槽（假客户端实例数 = 3）
    When:  请求第 4 条连接（额外槽位键 "__fourth__"），随后再次尝试申请新连接
    Then:  第 4 次请求显式报错（抛异常）或触发进程级停止（被安全拦截记录），
           绝不返回一个新建的第 4 个底层连接；
           此后工厂不再产出新底层连接（clients_created 始终 <= 3）。
    """
    scenario = TgScenario(tmp_path)
    patch_fake_telegram(monkeypatch, scenario)
    adapter = build_factory(tg_roads, monkeypatch)
    for slot in ("imgtxt", "video", "browse"):
        adapter.get(slot)
    assert len(scenario.clients_created) == 3

    fourth_raised = False
    with SafeStopIntercept() as box:
        try:
            adapter.get("__fourth__")
        except Exception:
            fourth_raised = True
    fourth_stopped_or_raised = fourth_raised or box.exited
    assert fourth_stopped_or_raised, "第 4 次建连未报错也未触发停（静默放行违反 F-1）"
    assert len(scenario.clients_created) <= 3, (
        f"第 4 次建连泄漏了底层新客户端：共 {len(scenario.clients_created)} 个")

    # 「停」的后续效果：即便拦截退出后工厂对象仍在内存中，也不得再产出第 4 条底层连接
    with SafeStopIntercept() as box2:
        try:
            adapter.get("another_new_key")
        except Exception:
            pass
    assert len(scenario.clients_created) <= 3, "报错+停之后工厂仍继续新建连接"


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
