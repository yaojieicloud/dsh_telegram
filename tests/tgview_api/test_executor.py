# -*- coding: utf-8 -*-
"""test_executor.py — 执行核心假客户端单测（REQ-1-1-3）。

断言清单（对应 docs/tasks/REQ-1-1-3.md）：
  1) 扫描完成 → scan_done/head 落盘先于排水（状态空洞修复）
  2) 排水积压 = 镜像 − 磁盘；崩溃（kill 模拟）于排水期 → 不重扫不重下
  3) 崩溃于扫描中 → 从游标续扫，已扫未下的媒体不丢
  4) 心跳停滞 → 有界判死并放行下一个条目
  5) 停止/取消 → 有界收尾不冻队列，重启续跑
  6) v1 queue.json 兼容加载（推导 phase，不改写 v1 字段）
  7) 统一执行器：存在即跳过 / 失败清残件 / 校验不过不转正 / idle 看门狗

运行：python tests/tgview_api/test_executor.py 或
      python -m unittest discover -s tests -p "test_*.py"（仓库根）
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tgview_api"))

from executor import (QueueExecutor, download_media_unified,  # noqa: E402
                      MIRROR_CAP, OVERLAP)

CID = 111
TITLE = "频道A"
QID = "%d_main" % CID


# ---- 假 Telegram 对象（类名与 telethon 类型一致，走 duck-typing 分类） ----

class MessageMediaPhoto:
    def __init__(self, size=1000):
        self.photo = types.SimpleNamespace(sizes=[types.SimpleNamespace(size=size)])


class MessageMediaVideo:
    def __init__(self, size=500000, duration=700):
        self.video = types.SimpleNamespace(size=size, duration=duration,
                                           width=1, height=1)


class FakeMsg:
    def __init__(self, mid, media=None, text=""):
        self.id = mid
        self.media = media
        self.text = text
        self.date = datetime(2026, 12, 27, 12, 0, 0)
        self.views = None
        self.grouped_id = None


class FakeClient:
    """假客户端：download_media 真实落盘（模拟 telethon 自动补 .jpg），
    get_messages(ids=) 供排水重建按 id 取对象。全部行为可注入。"""

    def __init__(self, msgs, *, delay=0.0, delays=None, fail_ids=frozenset(), hang=False):
        self.msgs = {m.id: m for m in msgs}
        self.downloads = []       # (mid, path)：跨执行器累计，断言不重复下载
        self.ids_calls = []
        self.delay = delay
        self.delays = dict(delays or {})  # 按 mid 覆盖延迟（崩溃测试确定性用）
        self.fail_ids = set(fail_ids)
        self.hang = hang

    async def download_media(self, msg, file=None, **kw):
        path = file + ".jpg"  # 模拟 telethon 给无扩展名路径自动补扩展名
        if self.hang:
            # 模拟 telethon cancel 失效的卡死协程：吞掉取消继续睡
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(3600)
        await asyncio.sleep(self.delays.get(msg.id, self.delay))
        if msg.id in self.fail_ids:
            raise RuntimeError("下载失败-注入")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * 1024)
        self.downloads.append((msg.id, path))
        return path

    async def get_messages(self, peer, ids=None, **kw):
        if ids is not None:
            self.ids_calls.append(list(ids))
            return [self.msgs.get(i) for i in ids]
        return []


class FakePager:
    """假翻页器：按 scope 顺序消费脚本页；页可以是 (msgs, next) 元组或
    返回该元组的（可挂死的）async 函数。记录全部调用供断言。"""

    def __init__(self, pages_by_scope):
        self.pages = {k: list(v) for k, v in pages_by_scope.items()}
        self.calls = []

    async def __call__(self, cid, scope, cursor):
        self.calls.append((cid, scope, cursor))
        seq = self.pages.get(scope)
        if not seq:
            return [], None
        item = seq.pop(0)
        if callable(item):
            res = item()
            if hasattr(res, "send"):  # coroutine
                res = await res
            return res
        return item


async def _hang_page():
    await asyncio.sleep(3600)
    return [], None


def std_msgs():
    """标准消息集：2 图 + 1 长视频 + 1 文本（page1）；1 图 + 1 短视频（page2）。"""
    return [
        FakeMsg(301, MessageMediaPhoto(), ""),
        FakeMsg(302, MessageMediaVideo(size=500000, duration=700), "标题B\n第二行"),
        FakeMsg(303, None, "正文一"),
        FakeMsg(201, MessageMediaPhoto(), ""),
        FakeMsg(202, MessageMediaVideo(size=300000, duration=60), ""),
    ]


def std_pages():
    return {"main": [
        (std_msgs()[0:3], 200),
        (std_msgs()[3:5], None),
    ]}


# ---- 工具 ----

def wait_until(cond, timeout=15.0, poll=0.05, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(poll)
    raise AssertionError("timeout %.1fs waiting: %s" % (timeout, what))


def make_loop():
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    return loop, th


def make_ex(tmp, client, pager, **over):
    loop, th = make_loop()

    async def cf():
        return client

    async def lt(c, p):
        return []

    kw = dict(
        loop=loop,
        journal_path=os.path.join(tmp, "queue.json"),
        mirror_dir=os.path.join(tmp, "mirror"),
        bulk_root=os.path.join(tmp, "bulk"),
        client_factory=cf, peer_factory=lambda cid: ("peer", cid),
        pager=pager, list_topics=lt, banned=lambda cid: False,
        pace_img=(0, 0), pace_vid=(0, 0), pace_page=(0, 0),
        dispatch_tick=0.1, poll_s=0.2, rpc_timeout=10.0, idle_timeout=3.0,
    )
    kw.update(over)
    ex = QueueExecutor(**kw)
    ex.start_dispatch()
    return ex, loop, th


def kill_ex(ex, loop, th):
    """模拟 kill -9：线程直接死，不写日志（恢复交给下一个实例）。"""
    ex.abort_for_test()
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)
    if ex._supervisor is not None:
        ex._supervisor.join(2)
    ex._dispatcher.join(2)


def media_files(tmp):
    root = os.path.join(tmp, "bulk", TITLE, "00_主消息流")
    if not os.path.isdir(root):
        return []
    return sorted(f for f in os.listdir(root) if f != "posts.md")


def promoted_files(tmp):
    """已完成并转正的媒体文件（非 .part 残件）。"""
    return [f for f in media_files(tmp) if ".part" not in f]


def download_counts(client):
    out = {}
    for mid, _p in client.downloads:
        out[mid] = out.get(mid, 0) + 1
    return out


def snap_item(ex, qid=QID):
    for it in ex.journal.snapshot()["items"]:
        if it["id"] == qid:
            return it
    return None


# ---- 测试 ----

class TestFullCycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgv-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fresh_run_full_cycle(self):
        """全新条目：scan → scan_done → drain → topics → done；计数与文件 1:1。"""
        client = FakeClient(std_msgs())
        ex, loop, th = make_ex(self.tmp, client, FakePager(std_pages()))
        try:
            ex.add(CID, None, TITLE)
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "done",
                       what="条目完成")
            it = snap_item(ex)
            self.assertEqual(it["phase"], "done")
            self.assertEqual(it["status"], "done")
            p = it["progress"]
            # 计数 1:1：2 图 + 1 长视频 + 1 短视频跳过 + 1 文本，5 条消息 2 页
            self.assertEqual((p["imgs"], p["vids"], p["skipped"], p["texts"]), (2, 1, 1, 1))
            self.assertEqual((p["msgs_seen"], p["pages"], p["errors"], p["drain_pending"]),
                             (5, 2, 0, 0))
            self.assertEqual(p["heads"]["main"], 303)
            # 水位持久化（v1 字段语义延续）
            self.assertEqual(it["progress"]["scan_at"]["main"], 303)
            # 文件：3 个媒体（301/302/201），每个只下一次
            files = media_files(self.tmp)
            self.assertEqual(len(files), 3)
            names = " ".join(files)
            self.assertIn("301_", names)
            self.assertIn("302_标题B", names)
            self.assertIn("201_", names)
            self.assertEqual(download_counts(client), {301: 1, 302: 1, 201: 1})
            # posts.md 落盘且去重格式正确
            posts = open(os.path.join(self.tmp, "bulk", TITLE, "00_主消息流", "posts.md"),
                         encoding="utf-8").read()
            self.assertIn("[303]", posts)
            # 镜像写入（v1 格式：msgs.all）
            mir = json.load(open(os.path.join(self.tmp, "mirror", "%d.json" % CID),
                                 encoding="utf-8-sig"))
            self.assertEqual(len(mir["msgs"]["all"]), 5)
        finally:
            kill_ex(ex, loop, th)

    def test_scan_done_head_persisted_before_drain(self):
        """【状态空洞修复】drain 进行中 head 已在盘上——崩溃窗口不再裸奔。"""
        client = FakeClient(std_msgs(), delay=0.4)
        ex, loop, th = make_ex(self.tmp, client, FakePager(std_pages()))
        try:
            ex.add(CID, None, TITLE)
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("phase") == "drain"
                       and (snap_item(ex) or {})["progress"]["drain_pending"] >= 1,
                       what="进入排水期")
            it = snap_item(ex)
            # 关键断言：排水尚未完成（还有积压），head 已经落盘
            self.assertEqual(it["progress"]["heads"]["main"], 303)
            self.assertGreaterEqual(it["progress"]["drain_pending"], 1)
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "done", what="完成")
        finally:
            kill_ex(ex, loop, th)


class TestCrashRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgv-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_crash_mid_drain_no_rescan(self):
        """崩溃于排水期：重启跳过扫描（pager 零调用），只补缺失文件；
        已转正的文件不重下（被中断的单元按设计重下——残件不转正）。"""
        # 确定性：201 快（先完成并转正），301/302 慢（kill 时仍在传输中）
        client = FakeClient(std_msgs(), delays={201: 0.1, 301: 2.0, 302: 2.0})
        pager_a = FakePager(std_pages())
        ex, loop, th = make_ex(self.tmp, client, pager_a)
        ex.add(CID, None, TITLE)
        ex.start()
        # 等"已转正"文件出现（.part 残件不算完成——设计语义）
        wait_until(lambda: (snap_item(ex) or {}).get("phase") == "drain"
                   and len(promoted_files(self.tmp)) >= 1, what="A 转正首个文件")
        kill_ex(ex, loop, th)  # kill -9：日志停留在 running/drain

        doc = json.load(open(os.path.join(self.tmp, "queue.json"), encoding="utf-8-sig"))
        self.assertEqual(doc["items"][0]["status"], "running")  # 崩溃现场
        self.assertEqual(doc["items"][0]["phase"], "drain")

        # B：同日志同目录新实例（新 loop），恢复必须不重扫
        pager_b = FakePager(std_pages())
        ex2, loop2, th2 = make_ex(self.tmp, client, pager_b)
        try:
            ex2.start()
            wait_until(lambda: (snap_item(ex2) or {}).get("status") == "done",
                       timeout=20, what="B 恢复完成")
            # 不重扫：B 从未调用 pager
            self.assertEqual(pager_b.calls, [])
            # 已转正的 201 不重下；被中断的 301/302 重下一次（残件不转正语义）
            self.assertEqual(download_counts(client), {201: 1, 301: 1, 302: 1})
            self.assertEqual(len(promoted_files(self.tmp)), 3)
        finally:
            kill_ex(ex2, loop2, th2)

    def test_crash_mid_scan_resume_cursor(self):
        """崩溃于扫描中：从游标续扫；已扫未下的媒体不丢（排水从镜像推导）。"""
        client = FakeClient(std_msgs())
        pages_a = {"main": [(std_msgs()[0:3], 200), _hang_page]}
        ex, loop, th = make_ex(self.tmp, client, FakePager(pages_a), rpc_timeout=30.0)
        ex.add(CID, None, TITLE)
        ex.start()
        # 第 1 页处理完（游标落盘）后在第 2 页挂住时杀掉
        wait_until(lambda: ex.journal.cursor(QID, "main") == 200, what="A 第 1 页完成")
        kill_ex(ex, loop, th)

        doc = json.load(open(os.path.join(self.tmp, "queue.json"), encoding="utf-8-sig"))
        self.assertEqual(doc["items"][0]["phase"], "scan")
        self.assertEqual(doc["items"][0]["progress"]["cursors"]["main"], 200)

        # B：从游标 200 续扫（第 2 页），page1 的媒体靠镜像推导补下——不丢件
        pages_b = {"main": [(std_msgs()[3:5], None)]}
        pager_b = FakePager(pages_b)
        ex2, loop2, th2 = make_ex(self.tmp, client, pager_b)
        try:
            ex2.start()
            wait_until(lambda: (snap_item(ex2) or {}).get("status") == "done",
                       timeout=20, what="B 续扫完成")
            # 续扫起点 = A 的游标
            self.assertEqual(pager_b.calls[0], (CID, "main", 200))
            # page1 + page2 的媒体全部落盘，各一次
            self.assertEqual(download_counts(client), {301: 1, 302: 1, 201: 1})
            self.assertEqual(len(media_files(self.tmp)), 3)
        finally:
            kill_ex(ex2, loop2, th2)


class TestSupervision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgv-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_heartbeat_stall_declared_dead(self):
        """心跳停滞：有界判死（failed + 心跳停滞），队列放行下一个条目。"""
        client = FakeClient(std_msgs())
        ex, loop, th = make_ex(self.tmp, client, FakePager(std_pages()),
                               hb_timeout=1.0, corpse_grace_s=1.0)
        orig_run = ex._run_item

        async def patched(item):
            if item["id"] == QID:
                await asyncio.sleep(3600)  # 挂死且从不刷心跳
            return await orig_run(item)

        ex._run_item = patched
        try:
            ex.add(CID, None, TITLE)
            ex.add(222, None, "频道B")
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "failed",
                       timeout=10, what="心跳停滞判死")
            self.assertIn("心跳停滞", (snap_item(ex) or {}).get("error", ""))
            # 队列已放行：第二个条目正常完成（结构不允许整队列冻结）
            wait_until(lambda: (snap_item(ex, "222_main") or {}).get("status") == "done",
                       timeout=20, what="第二个条目完成")
        finally:
            kill_ex(ex, loop, th)

    def test_stop_bounded_and_resume(self):
        """停止：有界收尾（不冻队列），条目回 pending 保留水位；重启续跑不重下。"""
        client = FakeClient(std_msgs(), delay=0.3)
        ex, loop, th = make_ex(self.tmp, client, FakePager(std_pages()),
                               stop_grace_s=3.0)
        try:
            ex.add(CID, None, TITLE)
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("phase") == "drain"
                       and len(media_files(self.tmp)) >= 1, what="进入排水")
            ex.stop()
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "pending",
                       timeout=6, what="停止后有界回到 pending")
            self.assertIn("手动停止", (snap_item(ex) or {}).get("error", ""))
            # 水位保留：phase 停在 drain，head 在盘上
            self.assertEqual((snap_item(ex) or {})["phase"], "drain")
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "done",
                       timeout=20, what="续跑完成")
            self.assertEqual(download_counts(client), {301: 1, 302: 1, 201: 1})
            self.assertEqual(len(media_files(self.tmp)), 3)
        finally:
            kill_ex(ex, loop, th)

    def test_cancel_running_item_bounded(self):
        """取消运行中条目：有界收尾不冻队列（v1 冻结死法回归测试）。"""
        client = FakeClient(std_msgs(), delay=0.3)
        ex, loop, th = make_ex(self.tmp, client, FakePager(std_pages()))
        try:
            ex.add(CID, None, TITLE)
            ex.start()
            wait_until(lambda: (snap_item(ex) or {}).get("phase") == "drain",
                       what="进入排水")
            ex.item_action(QID, "cancel")
            # 取消后有界收尾 + 自动续跑完成（队列从未冻结）
            wait_until(lambda: (snap_item(ex) or {}).get("status") == "done",
                       timeout=20, what="取消后队列继续推进至完成")
            self.assertEqual(download_counts(client), {301: 1, 302: 1, 201: 1})
        finally:
            kill_ex(ex, loop, th)


class TestCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgv-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v1_compat_load(self):
        """v1 queue.json 加载：推导 phase、保留 v1 字段、running→pending。"""
        v1 = {
            "state": "stopped",
            "items": [{
                "id": "9_main", "cid": 9, "topic": None, "title": "旧频道",
                "status": "pending", "error": "",
                "progress": {"heads": {"main": 50}, "cursors": {},
                             "scan_at": {"main": 80}},
            }, {
                "id": "8_main", "cid": 8, "topic": None, "title": "中断频道",
                "status": "running", "error": "",
                "progress": {"heads": {}, "cursors": {"main": 20},
                             "scan_at": {"main": 60}},
            }],
            "settings": {"video_min": 900},
        }
        with open(os.path.join(self.tmp, "queue.json"), "w", encoding="utf-8") as f:
            json.dump(v1, f, ensure_ascii=False)
        client = FakeClient([])
        ex, loop, th = make_ex(self.tmp, client, FakePager({}))
        try:
            snap = ex.journal.snapshot()
            by_id = {it["id"]: it for it in snap["items"]}
            # heads 有 main → topics（v1 heads 语义=主 scope 已完成）
            self.assertEqual(by_id["9_main"]["phase"], "topics")
            self.assertEqual(by_id["9_main"]["progress"]["heads"]["main"], 50)
            # running → pending（重启中断）+ cursor 保留 → phase=scan（续扫）
            self.assertEqual(by_id["8_main"]["status"], "pending")
            self.assertEqual(by_id["8_main"]["phase"], "scan")
            self.assertEqual(by_id["8_main"]["progress"]["cursors"]["main"], 20)
            # settings 延续
            self.assertEqual(snap["settings"]["video_min"], 900)
        finally:
            kill_ex(ex, loop, th)


class TestUnifiedDownloader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tgv-test-")
        self.loop, self.th = make_loop()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(2)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def test_existing_skip(self):
        base = os.path.join(self.tmp, "d", "101_已有")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        with open(base + ".jpg", "wb") as f:
            f.write(b"old")
        client = FakeClient([FakeMsg(101, MessageMediaPhoto())])
        got = self._run(download_media_unified(client, client.msgs[101], base))
        self.assertEqual(got, base + ".jpg")
        self.assertEqual(client.downloads, [])  # 未发下载

    def test_fail_cleans_part(self):
        base = os.path.join(self.tmp, "d", "102_失败")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        client = FakeClient([FakeMsg(102, MessageMediaPhoto())], fail_ids={102})
        with self.assertRaises(RuntimeError):
            self._run(download_media_unified(client, client.msgs[102], base))
        self.assertEqual([p for p in os.listdir(os.path.dirname(base))
                          if p.startswith("102_")], [])  # 残件清空

    def test_verify_fail_not_promoted(self):
        base = os.path.join(self.tmp, "d", "103_坏件")
        client = FakeClient([FakeMsg(103, MessageMediaPhoto())])
        with self.assertRaises(IOError) as cm:
            self._run(download_media_unified(
                client, client.msgs[103], base, verify=lambda p: (False, "坏")))
        self.assertIn("完整性校验失败", str(cm.exception))
        self.assertEqual([p for p in os.listdir(os.path.dirname(base))
                          if p.startswith("103_")], [])  # 校验不过不转正、不留残件

    def test_idle_watchdog_kills_hang(self):
        base = os.path.join(self.tmp, "d", "104_挂死")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        client = FakeClient([FakeMsg(104, MessageMediaPhoto())], hang=True)
        t0 = time.time()
        with self.assertRaises(TimeoutError):
            self._run(download_media_unified(
                client, client.msgs[104], base, idle_timeout=1.0, poll=0.4),
                timeout=8)
        self.assertLess(time.time() - t0, 6)  # 有界杀掉，不陪挂
        self.assertEqual([p for p in os.listdir(os.path.dirname(base))
                          if p.startswith("104_")], [])


    def test_part_suffix_gets_sniffed_extension(self):
        """【回归：真机 5632732903_1346 教训】telethon 对 base+".part" 原样保留
        （splitext 非空即不补），不像本文件 FakeClient 那样补 .jpg。
        嗅探补名 + 完验必须落在真扩展上（.part 会绕过 ffprobe）。"""
        base = os.path.join(self.tmp, "d", "105_嗅探")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        jpeg = b"\xff\xd8\xff\xe0" + b"j" * 2048

        class KeepsPartClient:
            def __init__(self):
                self.written = []

            async def download_media(self, msg, file=None, **kw):
                # telethon 语义：路径已有扩展名 → 原样写进 file 本身
                with open(file, "wb") as f:
                    f.write(jpeg)
                self.written.append(file)
                return file

        client = KeepsPartClient()
        seen = []

        def verify(p):
            seen.append(p)
            return (True, "")

        got = self._run(download_media_unified(
            client, FakeMsg(105, MessageMediaPhoto()), base, verify=verify))
        self.assertEqual(got, base + ".jpg")          # 转正名带真扩展
        self.assertTrue(os.path.exists(base + ".jpg"))
        self.assertFalse(os.path.exists(base))         # 不留无扩展名件
        self.assertEqual(seen, [base + ".jpg"])        # 完验跑在真扩展上
        self.assertEqual(client.written, [base + ".part"])

    def test_unsniffable_content_keeps_old_behavior(self):
        """识别不了的内容不硬补名：维持无扩展名落盘（_existing_any 裸名候选兜住）。"""
        base = os.path.join(self.tmp, "d", "106_未知")
        os.makedirs(os.path.dirname(base), exist_ok=True)

        class UnknownClient:
            async def download_media(self, msg, file=None, **kw):
                with open(file, "wb") as f:
                    f.write(b"\x00\x01\x02\x03" * 512)
                return file

        got = self._run(download_media_unified(
            UnknownClient(), FakeMsg(106, None), base))
        self.assertEqual(got, base)  # 无扩展名（与修复前行为一致，不炸）


if __name__ == "__main__":
    unittest.main(verbosity=2)
