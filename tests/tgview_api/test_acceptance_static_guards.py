# -*- coding: utf-8 -*-
"""REQ-7 静态边界验收用例（不 import 未实现模块，收集应为绿）。

覆盖：F-7 gentle_cache.py 删除；F-1 解散旧 5 worker（拆除第 4+ 连接的独立来源）。
对应任务单 K1（REQ-7-1-1）、K2（REQ-7-1-2）。
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TGVIEW_DIR = REPO_ROOT / "tgview_api"


def test_gentle_cache_py_deleted():
    # 覆盖：F-7（gentle_cache.py 删除）/ 不变量1 静态旁路面（独立脚本不得留第 4 连接源）
    """
    Given: 仓库中存在 tgview_api 包目录
    When:  检查遗留独立脚本 gentle_cache.py
    Then:  该文件已被物理删除（不再作为潜在第 4 连接源留存）
    """
    target = TGVIEW_DIR / "gentle_cache.py"
    assert not target.exists(), f"F-7 要求删除 {target}，但它仍存在"


def test_no_gentle_cache_references_in_source():
    # 覆盖：F-7 / K1 §4「grep 无 gentle_cache 引用」/ 不变量1（无绕行加第 4 连接路径）
    """
    Given: 项目运行时代码（tgview_api/*.py、index.js）
    When:  全文检索 gentle_cache 引用
    Then:  不存在任何残留引用（不会在启动/调用中拉起遗留独立连接脚本）
    """
    offenders: list[str] = []
    candidates = list(TGVIEW_DIR.glob("*.py")) + [REPO_ROOT / "index.js"]
    for p in candidates:
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        # 排除测试文件自身目录（glob 已限定 tgview_api/*.py）
        if "gentle_cache" in text:
            offenders.append(p.name)
    assert not offenders, f"运行时代码仍引用 gentle_cache：{offenders}"


def test_old_five_worker_pool_dismantled():
    # 覆盖：F-1（旧 5 个 worker 解散，不再有中间商）/ 不变量1（无 5 worker 独立建连路径）
    """
    Given: server.py / roads.py 代码文件
    When:  检查旧 5 worker 池常量 WORKERS = 5 是否仍保留
    Then:  不再存在 WORKERS = 5 的旧 worker 池定义（下载/预抓改走 3 路队列）
    """
    offenders: list[str] = []
    for name in ("server.py", "roads.py"):
        p = TGVIEW_DIR / name
        if not p.is_file():
            continue
        for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            s = line.strip()
            if s.startswith("WORKERS = 5") or s.startswith("WORKERS=5"):
                offenders.append(f"{name}:{lineno}: {s}")
    assert not offenders, f"旧 5 worker 池常量仍未解散：{offenders}"
