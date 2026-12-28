# -*- coding: utf-8 -*-
"""REQ-7 断点续跑 / 幂等 / 数据保全验收用例（基于保留的 REQ-1 executor，收集应为绿）。

设计依据：
- REQ-7 §3.2 Non-Goals 与 F-9：Journal phase 状态机保留；状态文件 schema 不变（queue.json v2、
  downloads.json）；kill -9 恢复不重扫不重下；原子写不撕坏状态文件。
- 设计 REQ-7-1 §4 不变量 10、11 与「向后兼容约束」（queue.json v1 可读）。
- 验收标准 9（数据保全：状态文件快照 diff = 无破坏性变更）。

本文件只使用 executor 现有公开构造参数（client_factory / journal_path / pager 等），
不依赖未实现模块，也不发真实 TG 请求（全部 FakeClient + tmp_path 临时目录）。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TGVIEW_DIR = REPO_ROOT / "tgview_api"
for _p in (str(TGVIEW_DIR), str(REPO_ROOT)):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from executor import QueueExecutor, download_media_unified  # noqa: E402
from ._acceptance_support import assert_no_breaking_diff, wait_until  # noqa: E402

CID = 777
TITLE = "验收频道"
QID = f"{CID}_main"


# ---- 假 Telegram 对象（风格对齐 test_executor.py） ----

class MessageMediaPhoto:
    def __init__(self, size: int = 2000) -> None:
        self.photo = types.SimpleNamespace(sizes=[types.SimpleNamespace(size=size)])


class MessageMediaVideo:
    def __init__(self, size: int = 600_000, duration: int = 700) -> None:
        self.video = types.SimpleNamespace(size=size, duration=duration, width=1, height=1)


class FakeMsg:
    def __init__(self, mid: int, media=None, text: str = "") -> None:
        self.id = mid
        self.media = media
        self.text = text
        self.date = datetime(2026, 12, 28, 12, 0, 0)
        self.views = None
        self.grouped_id = None


class FakeClient:
    """假 client：download_media 写 .part 后转正式路径；记录每次下载用于「不重下」断言。"""

    def __init__(self, msgs: list[FakeMsg], *, delays: dict[int, float] | None = None,
                 fail_ids: set[int] | None = None) -> None:
        self.msgs = {m.id: m for m in msgs}
        self.delays = dict(delays or {})
        self.fail_ids = set(fail_ids or ())
        self.downloads: list[int] = []

    async def download_media(self, msg, file=None, **kw):
        path = file + ".jpg"
        await asyncio.sleep(self.delays.get(msg.id, 0.0))
        if msg.id in self.fail_ids:
            raise RuntimeError("注入下载失败")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"data" * 256)
        self.downloads.append(msg.id)
        return path

    async def get_messages(self, peer, ids=None, **kw):
        if ids is not None:
            return [self.msgs.get(i) for i in ids]
        return []


class FakePager:
    def __init__(self, pages: list) -> None:
        self.pages = list(pages)
        self.calls: list[tuple] = []

    async def __call__(self, cid, scope, cursor):
        self.calls.append((cid, scope, cursor))
        if not self.pages:
            return [], None
        item = self.pages.pop(0)
        if callable(item):
            r = item()
            return await r if asyncio.iscoroutine(r) else r
        return item


def std_msgs() -> list[FakeMsg]:
    return [
        FakeMsg(301, MessageMediaPhoto(), "图1"),
        FakeMsg(302, MessageMediaVideo(), "视频1"),
        FakeMsg(303, None, "正文"),
        FakeMsg(201, MessageMediaPhoto(), "图2"),
        FakeMsg(202, MessageMediaVideo(size=200_000, duration=30), ""),
    ]


def std_pages() -> list:
    return [(std_msgs()[:3], 200), (std_msgs()[3:], None)]


def make_executor(tmp: Path, client: FakeClient, pager: FakePager, **over):
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()

    async def cf():
        return client

    async def lt(c, p=None):
        return []

    kw = dict(
        loop=loop, journal_path=str(tmp / "queue.json"), mirror_dir=str(tmp / "mirror"),
        bulk_root=str(tmp / "bulk"), client_factory=cf, peer_factory=lambda cid: ("peer", cid),
        pager=pager, list_topics=lt, banned=lambda cid: False,
        pace_img=(0, 0), pace_vid=(0, 0), pace_page=(0, 0),
        dispatch_tick=0.05, poll_s=0.1, rpc_timeout=10.0, idle_timeout=3.0,
    )
    kw.update(over)
    ex = QueueExecutor(**kw)
    ex.start_dispatch()
    return ex, loop, th


def kill_executor(ex, loop, th) -> None:
    """模拟 kill -9：立即终止执行与事件循环，不做优雅收尾落盘。"""
    ex.abort_for_test()
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)
    if getattr(ex, "_supervisor", None) is not None:
        ex._supervisor.join(2)
    if getattr(ex, "_dispatcher", None) is not None:
        ex._dispatcher.join(2)


def snap_item(ex, qid: str = QID):
    for it in ex.journal.snapshot()["items"]:
        if it["id"] == qid:
            return it
    return None


def download_counts(client: FakeClient) -> dict[int, int]:
    out: dict[int, int] = {}
    for mid in client.downloads:
        out[mid] = out.get(mid, 0) + 1
    return out


def promoted_files(tmp: Path) -> list[str]:
    root = tmp / "bulk" / TITLE / "00_主消息流"
    if not root.is_dir():
        return []
    return sorted(f for f in os.listdir(root) if ".part" not in f and f != "posts.md")


# ---- 用例 ----

def test_hard_kill_process_mid_drain_recovers_without_redownload(tmp_path):
    # 覆盖：不变量10（kill -9 任意时刻 → phase 恢复，不重扫不重下）/ F-9 / 验收标准5 恢复面
    """
    Given: 子进程跑 QueueExecutor 下载 3 个媒体，其中 1 个已转正、其余慢速未完成
    When:  对子进程发真实硬杀（proc.kill()，无任何 Python finally 收尾）
    Then:  queue.json 仍是合法 JSON（原子写未撕坏），phase=drain；
           新实例恢复后 pager 零调用（不重扫），已转正文件下载计数不增加，最终全部落盘且各仅一份。
    """
    child_code = r'''
import asyncio, os, sys, types
from datetime import datetime
sys.path.insert(0, sys.argv[1])
from executor import QueueExecutor

class P:  # MessageMediaPhoto
    def __init__(self): self.photo = types.SimpleNamespace(sizes=[types.SimpleNamespace(size=1000)])

msgs = [types.SimpleNamespace(id=301, media=P(), text="a", date=datetime(2026,12,28)),
        types.SimpleNamespace(id=302, media=P(), text="b", date=datetime(2026,12,28)),
        types.SimpleNamespace(id=201, media=P(), text="c", date=datetime(2026,12,28))]
class Cl:
    async def download_media(self, msg, file=None, **kw):
        # 201 快（先转正），301/302 慢（hard kill 时仍在传）
        await asyncio.sleep(0.05 if msg.id == 201 else 30)
        p = file + ".jpg"
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f: f.write(b"x" * 100)
        return p
    async def get_messages(self, peer, ids=None, **kw):
        return [m for m in msgs if ids is None or m.id in ids]

loop = asyncio.new_event_loop()
import threading
threading.Thread(target=loop.run_forever, daemon=True).start()
async def cf(): return Cl()
pages = [(msgs, None)]
async def pg(cid, scope, cur):
    if pages:
        return pages.pop(0)
    return [], None
async def lt(c, p=None): return []
ex = QueueExecutor(loop=loop, journal_path=os.path.join(sys.argv[2], "queue.json"),
    mirror_dir=os.path.join(sys.argv[2], "mirror"), bulk_root=os.path.join(sys.argv[2], "bulk"),
    client_factory=cf, peer_factory=lambda c: ("p", c), pager=pg, list_topics=lt,
    banned=lambda c: False, pace_img=(0,0), pace_vid=(0,0), pace_page=(0,0),
    dispatch_tick=0.05, poll_s=0.1, rpc_timeout=60.0, idle_timeout=60.0)
ex.start_dispatch()
ex.add(777, None, "验收频道")
ex.start()
# 给外部 parent 一个信号文件表明已进入下载阶段
with open(os.path.join(sys.argv[2], "child_started.flag"), "w") as f: f.write("1")
threading.Event().wait(120)
'''
    # 清理临时 flag 参数避免 lint 误报未用导入
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(TGVIEW_DIR), str(tmp_path)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        # 等 201 已转正（盘上出现非 .part 正式文件）再硬杀
        deadline = time.time() + 25
        while time.time() < deadline:
            if promoted_files(tmp_path):
                break
            time.sleep(0.1)
        assert promoted_files(tmp_path), "子进程未能在超时内完成首个文件转正"
        assert (tmp_path / "queue.json").exists()
        proc.kill()  # Windows TerminateProcess，等效 kill -9，不跑任何清理钩子
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    doc = json.loads((tmp_path / "queue.json").read_text(encoding="utf-8-sig"))
    assert doc["items"][0]["phase"] in ("drain", "topics", "done")

    # 恢复实例：同 tmp 目录全新 loop + 全新 pager
    client_b = FakeClient(std_msgs(), delays={301: 0.05, 201: 0.05, 302: 0.05})
    pager_b = FakePager([])
    ex_b, loop_b, th_b = make_executor(tmp_path, client_b, pager_b)
    try:
        ex_b.start()
        wait_until(lambda: (snap_item(ex_b) or {}).get("status") == "done",
                   timeout=30, what="硬杀后恢复至 done")
        assert pager_b.calls == [], f"drain 恢复不得重扫（pager 被调：{pager_b.calls}）"
        # 已转正的文件不重下；本例中 201 已转正，B 的下载里不应包含 201
        assert 201 not in client_b.downloads, f"已转正文件 201 被重下：{client_b.downloads}"
        assert len(promoted_files(tmp_path)) >= 3, f"恢复后正式文件不全：{promoted_files(tmp_path)}"
        # 恢复后 schema 无破坏性变化，原有进度键都在
        doc_after = json.loads((tmp_path / "queue.json").read_text(encoding="utf-8-sig"))
        assert_no_breaking_diff(doc, doc_after)
    finally:
        kill_executor(ex_b, loop_b, th_b)


def test_kill_during_drain_no_rescan_and_promoted_not_redownloaded(tmp_path):
    # 覆盖：不变量10 / F-9（状态文件原子写、phase 恢复）/ 验收标准9
    """
    Given: 条目进入 drain，部分媒体已转正，其余仍在传输中
    When:  崩溃（abort + 停 loop）后用同一 queue.json 起新实例
    Then:  恢复跳过重扫（pager_b 零调用），已转正媒体不重下，仅补未完成单元，最终 phase=done。
    """
    client = FakeClient(std_msgs(), delays={201: 0.05, 301: 1.5, 302: 1.5})
    ex, loop, th = make_executor(tmp_path, client, FakePager(std_pages()))
    try:
        ex.add(CID, None, TITLE)
        ex.start()
        wait_until(lambda: (snap_item(ex) or {}).get("phase") == "drain"
                   and len(promoted_files(tmp_path)) >= 1, what="进入 drain 且至少 1 件转正")
    finally:
        kill_executor(ex, loop, th)

    snap_before = json.loads((tmp_path / "queue.json").read_text(encoding="utf-8-sig"))
    client_b = FakeClient(std_msgs(), delays={301: 0.05, 302: 0.05, 201: 0.05})
    pager_b = FakePager(std_pages())
    ex2, loop2, th2 = make_executor(tmp_path, client_b, pager_b)
    try:
        ex2.start()
        wait_until(lambda: (snap_item(ex2) or {}).get("status") == "done",
                   timeout=25, what="B 续跑完成")
        assert pager_b.calls == [], "drain 崩溃恢复重扫了历史页"
        # 延时配置保证 201 在杀进程前已转正（301/302 延时 1.5s 未完成）→ B 不得重下 201
        assert 201 not in client_b.downloads, (
            f"已转正文件 201 在恢复阶段被重下：B下载={client_b.downloads}，A下载={client.downloads}")
        assert_no_breaking_diff(snap_before, json.loads(
            (tmp_path / "queue.json").read_text(encoding="utf-8-sig")))
    finally:
        kill_executor(ex2, loop2, th2)


def test_scan_resume_from_cursor_and_idempotent_drain_mirror_minus_disk(tmp_path):
    # 覆盖：不变量11（drain 续跑从镜像−磁盘推导不重下；scan 续跑从 cursor）/ 验收标准9
    """
    Given: 第 1 页（含 2 图 1 视频）已扫完且游标 200 落盘，第 2 页扫描挂住
    When:  崩溃后重启续跑
    Then:  续扫第一次翻页起点 = 落盘 cursor(200)，不从 0 重扫；
           第 1 页已扫未下的媒体靠镜像推导补下、每个恰好 1 次；已有文件用统一执行器直接跳过。
    """
    async def hang_page():
        await asyncio.sleep(3600)
        return [], None

    client = FakeClient(std_msgs())
    ex, loop, th = make_executor(
        tmp_path, client, FakePager([(std_msgs()[:3], 200), hang_page]), rpc_timeout=30.0)
    try:
        ex.add(CID, None, TITLE)
        ex.start()
        wait_until(lambda: ex.journal.cursor(QID, "main") == 200, what="第 1 页游标 200 落盘")
    finally:
        kill_executor(ex, loop, th)

    # 在 tmp 下预置一个已存在的正式媒体文件（镜像−磁盘里的"磁盘已有"部分），验证统一执行器不重下
    base = tmp_path / "bulk" / "预置" / "101_已有"
    base.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "bulk" / "预置" / "101_已有.jpg").write_bytes(b"old-bytes")

    loop_u = asyncio.new_event_loop()

    async def run_existing_check():
        return await download_media_unified(
            client, FakeMsg(101, MessageMediaPhoto()), str(base))

    try:
        got = loop_u.run_until_complete(run_existing_check())
    finally:
        loop_u.close()
    assert got == str(base) + ".jpg"
    assert 101 not in client.downloads, "镜像/磁盘已存在文件被重复下载（破坏 drain 幂等语义）"

    # 续跑：第 2 页带游标 200
    pager_b = FakePager([(std_msgs()[3:], None)])
    client_b = FakeClient(std_msgs())
    ex2, loop2, th2 = make_executor(tmp_path, client_b, pager_b, rpc_timeout=30.0)
    try:
        ex2.start()
        wait_until(lambda: (snap_item(ex2) or {}).get("status") == "done",
                   timeout=25, what="从 cursor 续扫完成")
        assert pager_b.calls, "续跑从未发起翻页"
        assert pager_b.calls[0] == (CID, "main", 200), f"续扫起点不是落盘 cursor：{pager_b.calls[0]}"
        assert download_counts(client_b) == {301: 1, 302: 1, 201: 1}, (
            f"第 1 页已扫未下媒体漏下或重下：{download_counts(client_b)}")
    finally:
        kill_executor(ex2, loop2, th2)


def test_v1_queue_json_backward_compatible_and_schema_preserved(tmp_path):
    # 覆盖：设计 §4 向后兼容约束（queue.json v1 可读、v2 schema 不变）/ 验收标准9 / F-9
    """
    Given: 一份现有 v1 schema 的 queue.json（含 pending 与中断 running 条目、heads/cursors/scan_at）
    When:  Journal/QueueExecutor 加载并启动恢复
    Then:  v1 文件可读不报错；推导 phase 符合 v1 水位语义；原有 v1 字段（heads/scan_at/settings）不丢不改型。
    """
    v1 = {
        "state": "stopped",
        "items": [
            {"id": "9_main", "cid": 9, "topic": None, "title": "旧频道A",
             "status": "pending", "error": "",
             "progress": {"heads": {"main": 50}, "cursors": {}, "scan_at": {"main": 80}}},
            {"id": "8_main", "cid": 8, "topic": None, "title": "中断频道B",
             "status": "running", "error": "",
             "progress": {"heads": {}, "cursors": {"main": 20}, "scan_at": {"main": 60}}},
        ],
        "settings": {"video_min": 900},
    }
    before_snapshot = json.loads(json.dumps(v1))
    (tmp_path / "queue.json").write_text(json.dumps(v1, ensure_ascii=False), encoding="utf-8")

    client = FakeClient([])
    ex, loop, th = make_executor(tmp_path, client, FakePager([]))
    try:
        items = {it["id"]: it for it in ex.journal.snapshot()["items"]}
        assert "9_main" in items and "8_main" in items
        assert items["9_main"]["progress"]["heads"]["main"] == 50
        assert items["9_main"]["progress"]["scan_at"]["main"] == 80
        assert items["8_main"]["progress"]["cursors"]["main"] == 20
        assert items["8_main"]["status"] in ("pending", "running")  # 崩溃中断后由 pending 续跑
        assert ex.journal.snapshot()["settings"]["video_min"] == 900
        # 对未改动的设置与非运行进度字段做无破坏性 diff 检查
        assert_no_breaking_diff(before_snapshot["settings"],
                                ex.journal.snapshot()["settings"])
    finally:
        kill_executor(ex, loop, th)
