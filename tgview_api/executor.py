# -*- coding: utf-8 -*-
"""executor.py — 缓存执行核心（REQ-1 重造版）

三层结构（设计依据 docs/design/REQ-1-1.md）：
  L1 Journal     queue.json v2 状态机：phase 表数据阶段、status 表执行位置；
                 每次迁移原子落盘（tmp+replace）；本轮计数进 progress.run，
                 与持久水位（heads/cursors/scan_at/topics_done_ids）分家
  L2 Supervisor  调度线程不再阻塞执行；每条目一个监督者线程，用线程级死表
                 （不经 asyncio loop）盯 run.hb，停滞即收尸三段式：
                 cancel → 有界等回收 → 承认悬空、判失败、放行队列
  L3 统一执行器   download_media_unified：存在即跳过 → .part → 体量上限 →
                 字节级 idle 看门狗 → 完整性校验 → 原子转正

关键不变量：
  1) running 条目要么心跳在走，要么在有界时间内被显式判死并放行；
  2) 排水积压是可推导状态：镜像已扫媒体消息 − 盘上已有文件。扫描只写镜像，
     排水永远从"镜像−磁盘"推导（内存队列不是事实源）——崩溃后不重扫不丢件；
  3) 下载落盘唯一标准：残件不转正为"已缓存"；
  4) 本模块零 telethon 依赖（loop/client/pager/verify 全注入），可独立做假客户端单测。
"""

import asyncio
import concurrent.futures
import glob
import inspect
import json
import os
import random
import re
import threading
import time
import uuid
from collections import deque

__all__ = ["QueueExecutor", "Journal", "download_media_unified"]

# ---- 常量（与 v1 行为对齐） ----
VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".wmv", ".ogv", ".3gp")
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MEDIA_EXTS = ("",) + VIDEO_EXTS + IMG_EXTS
# 增量/续扫的自愈重叠窗口（条）：扫过但没落盘的洞靠它补
OVERLAP = 200
# 队列扫描的镜像行数上限（每 scope；v1 读路径上限 3000，队列扫描放宽）
MIRROR_CAP = 10000
DEFAULT_VIDEO_MIN = 600
DEFAULT_HB_TIMEOUT = 300.0


def _sanitize(s, n):
    """标题消毒：剥文件系统非法字符，压空白，截断，空回退 untitled。"""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (s or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:n] if s else "") or "untitled"


def _txt(v):
    """TextWithEntities / None / str 统一转纯字符串。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    inner = getattr(v, "text", None)
    return inner if isinstance(inner, str) else str(v)


def _classify(m):
    """消息媒体分类。返回 (kind, duration)：img / vid / (None, None)。"""
    media = getattr(m, "media", None)
    if media is None:
        return None, None
    k = type(media).__name__
    if k == "MessageMediaPhoto":
        return "img", None
    if k == "MessageMediaVideo":
        return "vid", getattr(getattr(media, "video", None), "duration", None)
    if k == "MessageMediaDocument":
        doc = getattr(media, "document", None)
        mime = getattr(doc, "mime_type", "") or ""
        if mime.startswith("video/"):
            dur = None
            for a in (getattr(doc, "attributes", None) or []):
                if type(a).__name__ == "DocumentAttributeVideo":
                    dur = getattr(a, "duration", None)
                    break
            return "vid", dur
    return None, None


def _msg_size(m):
    """消息媒体字节数（照片/视频/文档形状兼容），拿不到返回 None。"""
    md = getattr(m, "media", None)
    if md is None:
        return None
    for attr_chain in (md, getattr(md, "video", None), getattr(md, "document", None)):
        v = getattr(attr_chain, "size", None) if attr_chain is not None else None
        if v:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    photo = getattr(md, "photo", None)
    if photo is not None:
        best = 0
        for s in (getattr(photo, "sizes", None) or []):
            v = getattr(s, "size", None)
            if v is None:
                inner = getattr(s, "sizes", None)
                if inner:
                    v = max(inner)
            try:
                best = max(best, int(v or 0))
            except (TypeError, ValueError):
                pass
        if best:
            return best
    return None


def _row_of(m):
    """telethon Message → 镜像行（v1 msg_row 同构，供 /messages 读路径消费）。"""
    row = {
        "id": m.id,
        "date": m.date.isoformat() if getattr(m, "date", None) else None,
        "text": _txt(getattr(m, "text", None))[:500],
        "views": getattr(m, "views", None),
        "media": None,
        "gid": getattr(m, "grouped_id", None),
    }
    media = getattr(m, "media", None)
    if media is not None:
        kind = type(media).__name__
        meta = {"kind": kind}
        if kind == "MessageMediaVideo":
            v = getattr(media, "video", None)
            meta.update({
                "mime": "video/mp4",
                "size": getattr(v, "size", None),
                "duration": getattr(v, "duration", None),
                "w": getattr(v, "width", None),
                "h": getattr(v, "height", None),
            })
        elif kind == "MessageMediaDocument":
            doc = getattr(media, "document", None)
            meta.update({
                "mime": getattr(doc, "mime_type", None),
                "size": getattr(doc, "size", None),
                "name": next((getattr(a.file, "name", None)
                              for a in (getattr(doc, "attributes", None) or [])
                              if hasattr(a, "file")), None),
            })
            for a in (getattr(doc, "attributes", None) or []):
                if type(a).__name__ == "DocumentAttributeVideo":
                    meta["duration"] = getattr(a, "duration", None)
                    meta["w"] = getattr(a, "w", None)
                    meta["h"] = getattr(a, "h", None)
                    break
        elif kind == "MessageMediaPhoto":
            best = 0
            for s in (getattr(getattr(media, "photo", None), "sizes", None) or []):
                v = getattr(s, "size", None)
                if v is None:
                    inner = getattr(s, "sizes", None)
                    if inner:
                        v = max(inner)
                try:
                    best = max(best, int(v or 0))
                except (TypeError, ValueError):
                    pass
            meta.update({"mime": "image/jpeg", "size": best})
        row["media"] = meta
    return row


def _mirror_key(scope):
    """执行 scope → v1 镜像存储键：main → all，topic{id} → {id}。"""
    return "all" if scope == "main" else scope[len("topic"):]


def _existing_any(base):
    """base 候选扩展名族里找已缓存文件（兼容 telethon 自动补扩展名）。"""
    for ext in MEDIA_EXTS:
        p = base + ext
        try:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                return p
        except OSError:
            pass
    return None


def _part_files(base):
    return [p for p in glob.glob(base + ".part*")]


def _part_total(base):
    total = 0
    for p in _part_files(base):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


def _remove_parts(base):
    for p in _part_files(base):
        try:
            os.remove(p)
        except OSError:
            pass


def _verify_default(path):
    """默认校验：非空即过（视频 ffprobe 校验由集成层注入）。"""
    try:
        return os.path.getsize(path) > 0, ""
    except OSError:
        return False, "stat-fail"


def _sniff_ext(path):
    """内容魔数 → 扩展名（TG 常见媒体格式），识别不了返回 ""。
    telethon 会保留 .part 后缀不补真扩展；补名靠这里，
    真扩展名还决定完验走不走 ffprobe（.part 会被放行）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return ""
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:4] == b"GIF8":
        return ".gif"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ".mkv"
    if head[4:8] == b"ftyp":
        return ".mp4"
    if head[4:8] == b"qt  ":
        return ".mov"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return ".avi"
    if head[:4] == b"\x30\x26\xb2\x75":
        return ".wmv"
    if head[:3] == b"FLV":
        return ".flv"
    return ""


def _promote(actual, base):
    """校验通过后的原子转正：part → base+ext。"""
    ext = os.path.splitext(actual)[1].lower()
    final = base + (ext if ext and ext != ".part" else "")
    if os.path.abspath(final) == os.path.abspath(actual):
        return actual
    if os.path.exists(final):
        # 竞态窗口内他人已落同名文件：保留现有，清本件
        try:
            os.remove(actual)
        except OSError:
            pass
        return final
    os.replace(actual, final)
    return final


async def download_media_unified(client, msg, base, *, verify=None, idle_timeout=120.0,
                                 poll=1.0, on_progress=None, deadline=None):
    """L3 统一下载执行器。

    存在即跳过（幂等）→ 写 {base}.part → 体量上限 + 字节级 idle 看门狗 →
    嗅探补名 → 完整性校验 → 原子转正。失败/中断清残件（坏文件不转正为"已缓存"）。
    telethon 对带扩展名的路径原样保留（base.part 不会变成 base.part.jpg），
    所以按内容嗅探补真扩展名再校验——否则 .part 会绕过 ffprobe 完验，
    转正后还是个没扩展名的文件（按扩展名过滤的下游面看不见它）。
    监控与转正都按候选族处理。on_progress 在字节增长时回调（集成层用来刷心跳）。
    """
    existing = _existing_any(base)
    if existing:
        return existing
    size = _msg_size(msg)
    if deadline is None:
        # 体量上限：300KB/s 假设，地板 600s 天花板 2400s（v1 预抓路径已验证公式）。
        # size 未知（照片/异常形状）走地板——不能用短限误杀慢链路
        deadline = min(2400.0, max(600.0, (size or 0) / 300000.0))
    part = base + ".part"
    fut = asyncio.ensure_future(client.download_media(msg, file=part))
    t0 = time.monotonic()
    last = -1
    idle = 0.0
    try:
        while not fut.done():
            # 等完成或超时：完成立即返回（快下载不陪等 poll），超时才做字节体检——
            # 轮询间隙不刷心跳会误触死表，完成即返把健康运行的 hb 断档压到最小
            _done, _ = await asyncio.wait({fut}, timeout=poll)
            if fut.done():
                break
            sz = _part_total(base)
            if sz != last:
                last = sz
                idle = 0.0
                if on_progress:
                    try:
                        on_progress(sz)
                    except Exception:
                        pass
            else:
                idle += poll
            if idle >= idle_timeout:
                # 字节级看门狗：掐本次传输。cancel 对卡死协程可能不生效——
                # 悬空任务由监督层收尸/进程重启兜底，本函数不无限等
                fut.cancel()
                raise TimeoutError("idle %.0fs 无字节增量" % idle)
            if time.monotonic() - t0 >= deadline:
                fut.cancel()
                raise TimeoutError("超过体量时限 %.0fs" % deadline)
        path = fut.result()
    except asyncio.CancelledError:
        fut.cancel()
        _remove_parts(base)
        raise
    except Exception:
        _remove_parts(base)
        raise
    actual = None
    if path and os.path.exists(str(path)) and os.path.getsize(str(path)) > 0:
        actual = str(path)
    if actual is None:
        actual = _existing_any(part)
    if not actual:
        _remove_parts(base)
        raise IOError("下载无产物")
    # telethon 对带扩展名的路径原样保留（base.part 不会补成真扩展）：
    # 先按内容嗅探补名再校验——否则按扩展名过滤的下游面看不见文件，
    # 完验也会被 .part 放行（ffprobe 不跑）。识别不了就维持现状，不硬补。
    if os.path.splitext(actual)[1].lower() in (".part", ""):
        ext = _sniff_ext(actual)
        if ext and ext in MEDIA_EXTS:
            named = base + ext
            if not os.path.exists(named):
                try:
                    os.replace(actual, named)
                    actual = named
                except OSError:
                    pass
    ok, reason = (verify or _verify_default)(actual)
    if not ok:
        _remove_parts(base)
        raise IOError("完整性校验失败: %s" % reason)
    return _promote(actual, base)


def _derive_phase_v1(item):
    """v1 条目 → v2 phase 推导（不改写 v1 字段，只影响恢复起点）。"""
    if item.get("status") == "done":
        return "done"
    heads = (item.get("progress") or {}).get("heads") or {}
    if item.get("topic") is not None:
        scope = "topic%d" % item["topic"]
        return "done" if heads.get(scope) else "scan"
    return "topics" if heads.get("main") else "scan"


class Journal:
    """L1 状态日志：queue.json v2 的唯一真相。线程安全；原子写。"""

    def __init__(self, path, *, log=None, video_min=DEFAULT_VIDEO_MIN):
        self._path = path
        self._lock = threading.RLock()
        self._log = log or (lambda msg: None)
        self._doc = {
            "version": 2,
            "state": "stopped",
            "settings": {"video_min": int(video_min)},
            "items": [],
        }

    # ---- 基础 ----
    @property
    def state(self):
        with self._lock:
            return self._doc["state"]

    def set_state(self, st):
        with self._lock:
            self._doc["state"] = st
            self._save()

    def video_min(self):
        with self._lock:
            return int(self._doc["settings"].get("video_min") or DEFAULT_VIDEO_MIN)

    def set_video_min(self, value):
        with self._lock:
            self._doc["settings"]["video_min"] = max(0, int(value or 0))
            self._save()

    def _save(self):
        """原子落盘（调用方必须已持锁）。"""
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._doc, f, ensure_ascii=False)
        os.replace(tmp, self._path)

    def _find(self, qid):
        return next((x for x in self._doc["items"] if x.get("id") == qid), None)

    def _item(self, qid):
        it = self._find(qid)
        if it is None:
            raise KeyError("no such queue item: %s" % qid)
        return it

    @staticmethod
    def _run_of(it):
        prog = it.setdefault("progress", {})
        run = prog.setdefault("run", {})
        return run

    def load(self):
        """加载（v1/v2 兼容）：running→pending（重启中断）；v1 推导 phase。"""
        with self._lock:
            try:
                with open(self._path, encoding="utf-8-sig") as f:
                    raw = json.load(f)
            except Exception:
                return
            items = []
            for it in (raw.get("items") or []):
                item = dict(it)
                prog = dict(item.get("progress") or {})
                if not raw.get("version") or raw.get("version", 1) < 2:
                    item["phase"] = _derive_phase_v1(item)
                item.setdefault("phase", "scan")
                prog.setdefault("cursors", {})
                prog.setdefault("heads", {})
                prog.setdefault("scan_at", {})
                prog.setdefault("topics_done_ids", [])
                prog["run"] = dict(prog.get("run") or {})
                if item.get("status") == "running":
                    item["status"] = "pending"
                    item["error"] = "重启中断"
                items.append(item)
            settings = dict(raw.get("settings") or {})
            settings.setdefault("video_min", DEFAULT_VIDEO_MIN)
            self._doc = {"version": 2, "state": raw.get("state") or "stopped",
                         "settings": settings, "items": items}

    # ---- 条目 CRUD ----
    def add(self, cid, topic, title):
        with self._lock:
            for it in self._doc["items"]:
                if it["cid"] == int(cid) and it.get("topic") == (int(topic) if topic else None):
                    return it
            qid = "%s_%s" % (cid, topic if topic else "main")
            it = {
                "id": qid, "cid": int(cid),
                "topic": int(topic) if topic else None,
                "title": title or str(cid), "status": "pending",
                "phase": "scan", "error": "",
                "progress": {"cursors": {}, "heads": {}, "scan_at": {},
                             "topics_done_ids": [], "run": {}},
            }
            self._doc["items"].append(it)
            self._save()
            return it

    def next_pending(self):
        with self._lock:
            return next((x for x in self._doc["items"] if x.get("status") == "pending"), None)

    def phase(self, qid):
        with self._lock:
            return self._item(qid).get("phase") or "scan"

    def set_phase(self, qid, phase):
        with self._lock:
            self._item(qid)["phase"] = phase
            self._save()

    def head(self, qid, scope):
        with self._lock:
            return (self._item(qid)["progress"].get("heads") or {}).get(scope)

    def cursor(self, qid, scope):
        with self._lock:
            return (self._item(qid)["progress"].get("cursors") or {}).get(scope)

    def topics_done(self, qid):
        with self._lock:
            return list(self._item(qid)["progress"].get("topics_done_ids") or [])

    def complete_scope(self, qid, scope, max_id, *, phase=None, total_posts=None):
        """【状态空洞修复的落点】扫描完成：head 落盘 + 游标清空 + phase 迁移
        在同一次原子写里完成——"扫完待排水"从此有盘上表示，崩溃不重扫。"""
        with self._lock:
            it = self._item(qid)
            prog = it["progress"]
            heads = prog.setdefault("heads", {})
            if max_id is not None and max_id > (heads.get(scope) or 0):
                heads[scope] = max_id
            prog.setdefault("cursors", {}).pop(scope, None)
            if phase:
                it["phase"] = phase
            if total_posts:
                it["total_posts"] = (it.get("total_posts") or 0) + int(total_posts)
            self._save()

    def set_cursor(self, qid, scope, value):
        with self._lock:
            self._item(qid)["progress"].setdefault("cursors", {})[scope] = value
            self._save()

    def set_scan_at(self, qid, scope, value):
        with self._lock:
            self._item(qid)["progress"].setdefault("scan_at", {})[scope] = value
            self._save()

    def mark_topic_done(self, qid, tid):
        with self._lock:
            ids = self._item(qid)["progress"].setdefault("topics_done_ids", [])
            if tid not in ids:
                ids.append(tid)
            self._save()

    # ---- run 计数（本轮临时，轮始重置） ----
    def begin_run(self, qid):
        with self._lock:
            it = self._item(qid)
            it["status"] = "running"
            it["started_at"] = time.time()
            it["error"] = ""
            it.setdefault("phase", "scan")
            prog = it["progress"]
            prog["run"] = {
                "run_id": uuid.uuid4().hex[:12],
                "pages": 0, "seen": 0, "imgs": 0, "vids": 0, "texts": 0,
                "skipped": 0, "errors": 0, "drain_pending": 0,
                "hb": time.time(),
            }
            self._save()

    def set_base(self, qid, imgs, vids, texts):
        """轮始基线（盘上已有），供面板"已缓存 N/总 M"。"""
        with self._lock:
            it = self._item(qid)
            it["base_imgs"], it["base_vids"], it["base_texts"] = int(imgs), int(vids), int(texts)
            it["base_cached"] = int(imgs) + int(vids) + int(texts)
            self._save()

    def touch(self, qid, **updates):
        """合并写 run 字段 + 心跳，一次落盘。"""
        with self._lock:
            run = self._run_of(self._item(qid))
            run.update(updates)
            run["hb"] = time.time()
            self._save()

    def touch_hb(self, qid):
        with self._lock:
            self._run_of(self._item(qid))["hb"] = time.time()
            self._save()

    def unit_done(self, qid, counter, *, skipped=False, error=False):
        """lane 单元收尾：计数 + 排水位扣减 + 心跳，一次落盘。"""
        with self._lock:
            run = self._run_of(self._item(qid))
            if counter:
                run[counter] = run.get(counter, 0) + 1
            if skipped:
                run["skipped"] = run.get("skipped", 0) + 1
            if error:
                run["errors"] = run.get("errors", 0) + 1
            run["drain_pending"] = max(0, run.get("drain_pending", 0) - 1)
            run["hb"] = time.time()
            self._save()

    def run_hb(self, qid):
        with self._lock:
            run = (self._find(qid) or {}).get("progress", {}).get("run") or {}
            return run.get("hb")

    def bump(self, qid, key, n=1):
        with self._lock:
            run = self._run_of(self._item(qid))
            run[key] = run.get(key, 0) + n
            run["hb"] = time.time()
            self._save()

    def finish(self, qid, status, error=""):
        with self._lock:
            it = self._item(qid)
            it["status"] = status
            it["error"] = error or ""
            if status in ("done", "failed", "skipped"):
                it["finished_at"] = time.time()
            elif "finished_at" in it:
                del it["finished_at"]
            self._save()

    # ---- 队列操作（v1 语义） ----
    def action(self, qid, act):
        with self._lock:
            it = self._find(qid)
            if it is None:
                return None
            if act == "cancel" and it.get("status") in ("pending", "running"):
                it["status"] = "cancelled"
            elif act == "retry" and it.get("status") in ("failed", "cancelled", "done", "skipped"):
                it["status"] = "pending"
                it["error"] = ""
            elif act == "rescan":
                prog = it.setdefault("progress", {})
                for k in ("cursors", "heads", "scan_at", "topics_done_ids", "run"):
                    prog.pop(k, None)
                it.pop("total_posts", None)
                it["phase"] = "scan"
                it["status"] = "pending"
                it["error"] = ""
            elif act == "remove":
                self._doc["items"] = [x for x in self._doc["items"] if x.get("id") != qid]
            self._save()
            return it

    def reorder(self, order):
        with self._lock:
            by_id = {x["id"]: x for x in self._doc["items"]}
            new = [by_id[i] for i in order if i in by_id]
            new += [x for x in self._doc["items"] if x["id"] not in order]
            self._doc["items"] = new
            self._save()

    def clear_done(self):
        with self._lock:
            self._doc["items"] = [x for x in self._doc["items"]
                                  if x.get("status") not in ("done", "cancelled")]
            self._save()

    def snapshot(self):
        """/queue 读快照：run 计数摊平进 progress（v1 client 兼容）+ phase。"""
        with self._lock:
            items = []
            for it in self._doc["items"]:
                prog = dict(it.get("progress") or {})
                run = dict(prog.get("run") or {})
                flat = {
                    "cursors": prog.get("cursors") or {},
                    "heads": prog.get("heads") or {},
                    "scan_at": prog.get("scan_at") or {},
                    "topics_done_ids": prog.get("topics_done_ids") or [],
                    # v1 老条目的计数在 progress 顶层——run 缺失时回退读它
                    "pages": run.get("pages", prog.get("pages", 0)),
                    "msgs_seen": run.get("seen", prog.get("msgs_seen", 0)),
                    "imgs": run.get("imgs", prog.get("imgs", 0)),
                    "vids": run.get("vids", prog.get("vids", 0)),
                    "texts": run.get("texts", prog.get("texts", 0)),
                    "skipped": run.get("skipped", prog.get("skipped", 0)),
                    "errors": run.get("errors", prog.get("errors", 0)),
                    "hb": run.get("hb", prog.get("hb", 0)),
                    "drain_pending": run.get("drain_pending", 0),
                }
                out = {k: v for k, v in it.items() if k != "progress"}
                out["progress"] = flat
                items.append(out)
            return {"state": self._doc["state"], "items": items,
                    "settings": dict(self._doc["settings"])}


class _RunCtx:
    """运行上下文：停止/取消信号的门面（协程内查询）。"""

    def __init__(self, ex, qid):
        self._ex = ex
        self._qid = qid

    def stop_now(self):
        return self._ex._stop_event.is_set() or self._qid in self._ex._item_stop


class _ItemSupervisor(threading.Thread):
    """L2 监督者：一條目一线程。线程级死表盯心跳；收尸三段式。

    死表读 Journal 的 run.hb（锁内快照），不经 asyncio loop——loop 被压死
    不会瘫痪死表，这正是 v1「超时集体失效」死法的构造性解。
    """

    def __init__(self, ex, item):
        super().__init__(daemon=True, name="tgv-sup-" + item["id"])
        self.ex = ex
        self.item = item
        self.qid = item["id"]
        self.outcome = None

    def run(self):
        ex = self.ex
        qid = self.qid
        ex.journal.begin_run(qid)
        try:
            fut = asyncio.run_coroutine_threadsafe(ex._run_item(self.item), ex.loop)
        except Exception as exc:
            ex.journal.finish(qid, "failed", "提交协程失败: %s" % exc)
            self.outcome = "failed"
            return
        self.fut = fut
        outcome = None
        stop_since = None
        while True:
            if ex._dead:
                # 测试硬中止（模拟 kill -9）：不写日志不收尸，留给下一进程恢复
                self.outcome = None
                return
            if ex.journal.state == "paused":
                time.sleep(ex.poll_s)
                continue
            try:
                fut.result(timeout=ex.poll_s)
                outcome = "done"
                break
            except concurrent.futures.TimeoutError:
                pass
            except (concurrent.futures.CancelledError, asyncio.CancelledError):
                outcome = "cancelled"
                break
            except Exception as exc:
                outcome = ("failed", ("%s: %s" % (type(exc).__name__, exc))[:200])
                break
            # 停止/取消：先给宽限让协程自收（单元边界检查），超时强 cancel
            if ex._stop_event.is_set() or qid in ex._item_stop:
                if stop_since is None:
                    stop_since = time.monotonic()
                elif time.monotonic() - stop_since > ex.stop_grace_s:
                    ex._log("[%s] 停止宽限 %.0fs 未返回，cancel" % (qid, ex.stop_grace_s))
                    fut.cancel()
                time.sleep(ex.poll_s)
                continue
            # 心跳死表（线程级）
            hb = ex.journal.run_hb(qid)
            if hb is not None and (time.time() - hb) > ex.hb_timeout:
                age = int(time.time() - hb)
                ex._log("[%s] 心跳停滞 %ds：收尸三段式（cancel → %.0fs 有界回收）"
                        % (qid, age, ex.corpse_grace_s))
                fut.cancel()
                try:
                    fut.result(timeout=ex.corpse_grace_s)
                except Exception:
                    pass
                outcome = ("failed", "心跳停滞 %ds（收尸后判悬空，队列已放行）" % age)
                break
        self._finalize(outcome)

    def _finalize(self, outcome):
        ex = self.ex
        qid = self.qid
        if outcome == "done":
            if ex._stop_event.is_set() or qid in ex._item_stop:
                outcome = "stopped"
        if outcome == "done":
            if ex.journal.phase(qid) == "done":
                ex.journal.finish(qid, "done")
                ex._log("[%s] 缓存完成" % qid)
            else:
                ex.journal.finish(qid, "failed", "协程提前返回（phase=%s）" % ex.journal.phase(qid))
        elif outcome in ("stopped", "cancelled"):
            ex.journal.finish(qid, "pending", "手动停止，待重试")
            ex._log("[%s] 已停止（保留水位，可续跑）" % qid)
        else:
            ex.journal.finish(qid, "failed", outcome[1])
        ex._item_stop.discard(qid)
        self.outcome = outcome if isinstance(outcome, str) else "failed"


class QueueExecutor:
    """缓存队列执行器（L2 调度 + L1 日志 + L3 执行的组装层）。

    依赖全注入（loop/client_factory/pager/list_topics/verify/banned/路径），
    保证模块可独立 import 做假客户端单测，不触发网络。
    """

    def __init__(self, *, loop, journal_path, mirror_dir, bulk_root,
                 client_factory, peer_factory, pager,
                 list_topics=None, verify=None, banned=None, video_downloader=None, log=None,
                 video_min=DEFAULT_VIDEO_MIN, hb_timeout=DEFAULT_HB_TIMEOUT,
                 poll_s=5.0, corpse_grace_s=60.0, stop_grace_s=30.0,
                 dispatch_tick=2.0, rpc_timeout=90.0, idle_timeout=120.0,
                 pace_img=(0.8, 2.0), pace_vid=(3.0, 8.0), pace_page=(2.0, 5.0)):
        self.loop = loop
        self.journal = Journal(journal_path, video_min=video_min)
        self.journal.load()
        self.mirror_dir = mirror_dir
        self.bulk_root = bulk_root
        self._client_factory = client_factory
        self._peer_factory = peer_factory
        self.pager = pager
        self.list_topics = list_topics or (lambda client, peer: [])
        self.verify = verify or _verify_default
        self._banned = banned or (lambda cid: False)
        # drain 视频 lane 的分片并行下载（app 注入 _download_video_cached 适配，跟手动/播放一条路）；
        # None 时回落 download_media_unified 单流（大视频会撞路 job 90s 超时）
        self._video_downloader = video_downloader
        self._ext_log = log or (lambda msg: None)
        self._logs = deque(maxlen=300)
        self.hb_timeout = float(hb_timeout)
        self.poll_s = float(poll_s)
        self.corpse_grace_s = float(corpse_grace_s)
        self.stop_grace_s = float(stop_grace_s)
        self.dispatch_tick = float(dispatch_tick)
        self.rpc_timeout = float(rpc_timeout)
        self.idle_timeout = float(idle_timeout)
        self.pace_img = tuple(pace_img)
        self.pace_vid = tuple(pace_vid)
        self.pace_page = tuple(pace_page)
        self._stop_event = threading.Event()
        self._item_stop = set()
        self._paused = False
        self._dead = False
        self._supervisor = None
        self._mirror_lock = threading.Lock()
        self._text_seen = {}
        os.makedirs(self.mirror_dir, exist_ok=True)
        os.makedirs(self.bulk_root, exist_ok=True)
        self._dispatcher = threading.Thread(target=self._dispatch_loop, daemon=True,
                                            name="tgv-dispatch")

    # ---- 生命周期 ----
    def start_dispatch(self):
        self._dispatcher.start()

    def start(self):
        """队列启动（清除停止标记，state=running）。"""
        self._stop_event.clear()
        self._paused = False
        self.journal.set_state("running")
        self._log("[queue] 启动")

    def pause(self):
        self._paused = True
        self.journal.set_state("paused")
        self._log("[queue] 暂停（当前项下完再停）")

    def stop(self):
        self._stop_event.set()
        self.journal.set_state("stopped")
        self._log("[queue] 停止（掐当前项）")

    def close(self, join_timeout=5.0):
        """优雅关闭（测试/停机用）：停线程，不动日志。"""
        self._dead = True
        self._stop_event.set()
        for t in (self._dispatcher, self._supervisor):
            if t is not None and t.is_alive():
                t.join(join_timeout)

    def abort_for_test(self):
        """模拟 kill -9：线程直接死，不写任何日志（恢复交给下一个实例）。"""
        self._dead = True

    # ---- 队列操作（HTTP 挂接点） ----
    def add(self, cid, topic, title):
        return self.journal.add(cid, topic, title)

    def item_action(self, qid, action):
        it = self.journal.action(qid, action)
        if action == "cancel" and it is not None and it.get("status") == "cancelled":
            # v1 语义：运行中条目的取消交给监督者掐（pending 的直接置 cancelled）
            cur = self._supervisor
            if cur is not None and cur.is_alive() and cur.qid == qid:
                self.journal.finish(qid, "running", "")
                self._item_stop.add(qid)
        return it

    def set_video_min(self, value):
        self.journal.set_video_min(value)

    def reorder(self, order):
        self.journal.reorder(order)

    def clear_done(self):
        self.journal.clear_done()

    def snapshot(self):
        snap = self.journal.snapshot()
        snap["log"] = list(self._logs)[-120:]
        return snap

    # ---- 内部：日志 ----
    def _log(self, msg):
        line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
        self._logs.append(line)
        try:
            self._ext_log(line)
        except Exception:
            pass

    # ---- 内部：调度线程 ----
    def _dispatch_loop(self):
        while not self._dead:
            time.sleep(self.dispatch_tick)
            try:
                if self._dead:
                    return
                if self.journal.state != "running":
                    continue
                sup = self._supervisor
                if sup is not None:
                    if sup.is_alive():
                        continue
                    if sup.outcome is None:
                        # 监督者线程死亡且无结论（进程级异常）：判死放行
                        self.journal.finish(sup.qid, "failed", "监督者线程死亡（进程级异常）")
                        self._log("[%s] 监督者线程死亡，判失败放行" % sup.qid)
                    self._supervisor = None
                item = self.journal.next_pending()
                if item is None:
                    continue
                if self._banned(int(item["cid"])):
                    self.journal.finish(item["id"], "skipped",
                                        "频道封禁，跳过（解除封禁后点重试可恢复）")
                    self._log("[%s] 封禁跳过" % item["id"])
                    continue
                sup = _ItemSupervisor(self, dict(item))
                self._supervisor = sup
                sup.start()
                self._log("[%s] 开始 · %s" % (item["id"], item.get("title") or ""))
            except Exception as exc:
                self._log("[dispatch] %s: %s" % (type(exc).__name__, exc))

    # ---- 依赖注入：按路取连接（REQ-7-1-4/5/6） ----
    def _client_for(self, road):
        """从 client_factory 按路取"客户端"（imgtxt=扫描/图片 lane，video=视频 lane）。
        工厂接受 road 参数就传；零参工厂（REQ-1 假客户端单测/旧接线）原样调用，保持兼容。
        返回物可以是真 client，也可以是 roads.RoadProxy（调用 marshal 到该路 loop）。"""
        async def _get():
            try:
                fn = self._client_factory
                n = len([p for p in inspect.signature(fn).parameters.values()
                         if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
                         and (p.default is p.empty or p.kind is p.VAR_POSITIONAL)])
            except (TypeError, ValueError):
                n = 0
            if n >= 1:
                r = fn(road)
            else:
                r = fn()
            return await r if inspect.isawaitable(r) else r
        return _get()

    # ---- 内部：协程（条目执行） ----
    async def _guarded(self, fn):
        """RPC 守卫：单次封顶 rpc_timeout；FloodWait 短退让重试一次。"""
        for attempt in (0, 1):
            try:
                return await asyncio.wait_for(fn(), self.rpc_timeout)
            except Exception as exc:
                if type(exc).__name__ == "FloodWaitError" and attempt == 0:
                    wait = int(getattr(exc, "value", 0) or 0)
                    if 0 < wait <= 120:
                        await asyncio.sleep(wait + random.randint(1, 3))
                        continue
                raise

    async def _pace(self, ctx, lo, hi):
        """人肉节奏：暂停门 + 随机间隔（测试传 (0,0) 跳过）。"""
        while self._paused and not ctx.stop_now():
            await asyncio.sleep(0.3)
        if hi and hi > 0:
            await asyncio.sleep(random.uniform(lo, hi))

    async def _run_item(self, item):
        """条目协程：按 Journal 的 phase 决定从哪继续（崩溃恢复入口）。"""
        qid = item["id"]
        cid = int(item["cid"])
        topic = item.get("topic")
        ctx = _RunCtx(self, qid)
        client = await self._client_for("imgtxt")   # 扫描 / 图片 lane / 批量取消息走图片文本路
        peer = self._peer_factory(cid)
        root = os.path.join(self.bulk_root, _sanitize(item.get("title") or str(cid), 60))
        self._set_base_stats(qid, root)
        if topic is not None:
            # 话题条目：单 scope 走完 scan → scan_done → drain → done。
            # 已完成（phase=done）也照跑：head 存在时 _scan_scope 自动走增量
            # （重试 = 只补新消息，v1 语义）
            scope = "topic%d" % int(topic)
            folder = os.path.join(root, scope)
            max_id, seen = await self._scan_scope(ctx, qid, cid, scope, folder, client, peer)
            if ctx.stop_now():
                return
            self.journal.complete_scope(qid, scope, max_id, phase="scan_done",
                                        total_posts=seen)
            await self._drain_scope(ctx, qid, cid, scope, folder, client, peer,
                                    phase="drain")
            if ctx.stop_now():
                return
            self.journal.set_phase(qid, "done")
            return
        phase = self.journal.phase(qid)
        if phase in ("scan", "done"):
            # done 也走扫描分支 = 增量核对（head 有且无 cursor → 增量模式）
            max_id, seen = await self._scan_scope(
                ctx, qid, cid, "main", os.path.join(root, "00_主消息流"), client, peer)
            if ctx.stop_now():
                return
            self.journal.complete_scope(qid, "main", max_id, phase="scan_done",
                                        total_posts=seen)
            phase = "scan_done"
        if phase in ("scan_done", "drain"):
            folder = os.path.join(root, "00_主消息流")
            await self._drain_scope(ctx, qid, cid, "main", folder, client, peer,
                                    phase="drain")
            if ctx.stop_now():
                return
            phase = "topics"
            self.journal.set_phase(qid, "topics")
        if phase == "topics":
            topics = await self._guarded(lambda: self.list_topics(client, peer)) or []
            for tid, _ttitle in topics:
                if ctx.stop_now():
                    return
                if tid in self.journal.topics_done(qid):
                    continue
                scope = "topic%d" % tid
                folder = os.path.join(root, scope)
                max_id, seen = await self._scan_scope(ctx, qid, cid, scope, folder, client, peer)
                if ctx.stop_now():
                    return
                self.journal.complete_scope(qid, scope, max_id, total_posts=seen)
                await self._drain_scope(ctx, qid, cid, scope, folder, client, peer)
                if ctx.stop_now():
                    return
                self.journal.mark_topic_done(qid, tid)
            self.journal.set_phase(qid, "done")

    def _set_base_stats(self, qid, root):
        """轮始基线：盘上已有 imgs/vids/texts（整频道目录）。"""
        imgs = vids = texts = 0
        for dirpath, _dn, fnames in os.walk(root):
            for fn in fnames:
                ext = os.path.splitext(fn)[1].lower()
                if fn == "posts.md":
                    try:
                        with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                            texts += len(re.findall(r"^\[(\d+)\]", f.read(), re.M))
                    except (OSError, UnicodeDecodeError):
                        pass
                elif ext in VIDEO_EXTS:
                    vids += 1
                elif ext in IMG_EXTS:
                    imgs += 1
        self.journal.set_base(qid, imgs, vids, texts)

    # ---- 内部：扫描 ----
    async def _scan_scope(self, ctx, qid, cid, scope, folder, client, peer):
        """扫描一个 scope：翻页 → 镜像 → posts.md（不下载、不入内存队列——
        排水永远从"镜像−磁盘"推导，内存不是事实源）。

        模式：cursor 有 → 续扫（从游标往旧翻）；
              head 有且无 cursor → 增量（只处理 head-OVERLAP 之后的窗口）；
              都无 → 全量（起步记 scan_at）。返回 (max_id, seen)。
        """
        cursor = self.journal.cursor(qid, scope)
        head = self.journal.head(qid, scope)
        floor = (head - OVERLAP + 1) if (head is not None and cursor is None) else None
        max_id = head
        seen = 0
        pages = 0
        first_full = head is None and cursor is None
        while not ctx.stop_now():
            raw, next_cursor = await self._guarded(
                lambda c=cursor: self.pager(cid, scope, c))
            raw = list(raw or [])
            if not raw:
                break
            page_max = max(m.id for m in raw)
            page_min = min(m.id for m in raw)
            if max_id is None or page_max > max_id:
                max_id = page_max
            if first_full and pages == 0:
                self.journal.set_scan_at(qid, scope, page_max)
            msgs = [m for m in raw if m.id >= floor] if floor is not None else raw
            if msgs:
                self._mirror_merge(cid, _mirror_key(scope), [_row_of(m) for m in msgs])
                for m in msgs:
                    txt = _txt(getattr(m, "text", None)).strip()
                    if txt and getattr(m, "media", None) is None:
                        self._append_text(qid, folder, m)
                pages += 1
                seen += len(msgs)
                self.journal.touch(qid, pages=pages, seen=seen)
            if next_cursor is not None:
                self.journal.set_cursor(qid, scope, next_cursor)
            if next_cursor is None:
                break
            if floor is not None and page_min < floor:
                break  # 增量：翻过重叠窗口下界即停
            await self._pace(ctx, *self.pace_page)
            cursor = next_cursor
        return max_id, seen

    # ---- 内部：排水 ----
    def _missing_media(self, cid, mkey, folder):
        """排水积压推导：镜像已扫媒体消息 − 盘上已有文件。"""
        rows = self._mirror_rows(cid, mkey)
        out = []
        for row in rows:
            media = row.get("media") or {}
            kind = media.get("kind") or ""
            mime = media.get("mime") or ""
            if not (kind == "MessageMediaPhoto" or kind == "MessageMediaVideo"
                    or mime.startswith("video/")):
                continue
            mid = row.get("id")
            if mid is None:
                continue
            base = os.path.join(folder, "%s_%s" % (mid, self._title_from_row(row)))
            if not _existing_any(base):
                out.append((mid, base))
        return out

    def _title_from_row(self, row):
        text = (row.get("text") or "").strip()
        line = text.splitlines()[0] if text else ""
        return _sanitize(line or "媒体帖", 80)

    async def _drain_scope(self, ctx, qid, cid, scope, folder, client, peer, *, phase=None):
        """排水：推导积压（镜像 − 磁盘）→ 双 lane（图/视频）人肉节奏下载。

        lane 先启动、阻塞等队列；批量取消息循环边取边喂——取与下交错，
        消掉"先全取再下"的假死窗口。drain_pending 开局即落盘真实积压
        （UI 不再显示 0），unit_done 逐单元递减；每批刷一次心跳——
        死表不会在长取消息阶段误杀。
        """
        if phase:
            self.journal.set_phase(qid, phase)
        missing = self._missing_media(cid, _mirror_key(scope), folder)
        img_q = asyncio.Queue()
        vid_q = asyncio.Queue()
        vm = self.journal.video_min()
        vid_client = await self._client_for("video")   # 视频 lane 走视频路（REQ-7-1-5）
        lanes = [
            asyncio.ensure_future(self._lane(ctx, qid, img_q, False, client)),
            asyncio.ensure_future(self._lane(ctx, qid, vid_q, True, vid_client)),
        ]
        try:
            self.journal.touch(qid, drain_pending=len(missing))
            for i in range(0, len(missing), 100):
                if ctx.stop_now():
                    break
                self.journal.touch(qid)  # 每批刷心跳：长取消息阶段死表不误杀
                batch = missing[i:i + 100]
                ids = [mid for mid, _ in batch]
                msgs = await self._guarded(
                    lambda ids=ids: client.get_messages(peer, ids=ids))
                for (mid, base), m in zip(batch, msgs or []):
                    if m is None:
                        self.journal.unit_done(qid, None, skipped=True)
                        continue
                    kind, dur = _classify(m)
                    if kind == "img":
                        img_q.put_nowait((m, base))
                    elif kind == "vid":
                        if dur is None or dur <= vm:
                            self.journal.unit_done(qid, None, skipped=True)
                            self._log("[%s] 视频 %ss 低于门槛 %ss，跳过" % (mid, dur, vm))
                        else:
                            vid_q.put_nowait((m, base))
                if i + 100 < len(missing):
                    await self._pace(ctx, 0.3, 0.8)
            img_q.put_nowait((None, None))
            vid_q.put_nowait((None, None))
            if ctx.stop_now():
                # 停止：排空计数让 join 立即返回（lane 也会自行退出）
                for q in (img_q, vid_q):
                    while True:
                        try:
                            q.get_nowait()
                            q.task_done()
                        except asyncio.QueueEmpty:
                            break
            await img_q.join()
            await vid_q.join()
        finally:
            # 僵尸防线：无论如何都掐 lane（v1 僵尸撞车的构造性修复）
            for lk in lanes:
                lk.cancel()
            await asyncio.gather(*lanes, return_exceptions=True)

    async def _lane(self, ctx, qid, queue, is_video, client):
        """排水 lane：图片/视频两速。task_done 唯一扣点在 finally（v1 双扣教训）。"""
        while True:
            while self._paused and not ctx.stop_now():
                await asyncio.sleep(0.2)
            m, base = await queue.get()
            try:
                if m is None:
                    return
                if ctx.stop_now():
                    # 停止：排空剩余计数防 join 挂（lane 自行退出，v1 冻结教训）
                    while True:
                        try:
                            queue.get_nowait()
                            queue.task_done()
                        except asyncio.QueueEmpty:
                            break
                    return
                raw_text = _txt(getattr(m, "text", None)).strip()
                line = raw_text.splitlines()[0] if raw_text else ""
                title = _sanitize(line or "媒体帖", 80)
                if _existing_any(base):
                    self.journal.unit_done(qid, None, skipped=True)
                    continue
                await self._pace(ctx, *(self.pace_vid if is_video else self.pace_img))
                self._log("[%s] %s · 开始缓存…" % (m.id, title[:24]))
                if is_video and self._video_downloader is not None:
                    # 视频走分片并行（_download_video_cached 标准，跟手动/播放一条路）：
                    # 大视频分片拉、全带宽、90s 路 job 封顶内下完，不再单流超时
                    path = await self._video_downloader(
                        client, m, base, self.verify,
                        lambda *_a: self.journal.touch_hb(qid))
                else:
                    path = await download_media_unified(
                        client, m, base, verify=self.verify,
                        idle_timeout=self.idle_timeout, poll=2.0,
                        # 注意：download_media_unified 回调带字节数参数（on_progress(sz)），
                        # lambda 必须收参——0 参 lambda 会 TypeError 被吞，下载期心跳断档
                        on_progress=lambda *_a: self.journal.touch_hb(qid))
                sz = os.path.getsize(path) if path else 0
                self.journal.unit_done(qid, "vids" if is_video else "imgs")
                self._log("[%s] %s · 缓存完成（%s）" % (m.id, title[:24], _fmt_sz(sz)))
                if is_video and sz > 10 * 1024 * 1024:
                    await asyncio.sleep(min(15.0, sz / (10 * 1024 * 1024)))
            except asyncio.CancelledError:
                _remove_parts(base)
                raise
            except Exception as exc:
                self.journal.unit_done(qid, None, error=True)
                self._log("[%s] 缓存失败（%s: %s）"
                          % (getattr(m, "id", "?"), type(exc).__name__, str(exc)[:80]))
            finally:
                # v1 双扣 task_done 冻结事故的教训：唯一扣点，业务分支只 continue/raise
                self.journal.touch_hb(qid)
                queue.task_done()

    # ---- 内部：镜像 / posts.md ----
    def _mirror_path(self, cid):
        return os.path.join(self.mirror_dir, "%s.json" % cid)

    def _mirror_rows(self, cid, mkey):
        try:
            with open(self._mirror_path(cid), encoding="utf-8-sig") as f:
                doc = json.load(f)
            return (doc.get("msgs") or {}).get(mkey) or []
        except Exception:
            return []

    def _mirror_merge(self, cid, mkey, rows):
        """镜像合并（按 id 去重排序，原子写）。"""
        with self._mirror_lock:
            try:
                with open(self._mirror_path(cid), encoding="utf-8-sig") as f:
                    doc = json.load(f)
            except Exception:
                doc = {}
            store = doc.setdefault("msgs", {})
            old = {r["id"]: r for r in (store.get(mkey) or [])}
            for r in rows:
                old[r["id"]] = r
            store[mkey] = [old[k] for k in sorted(old)][-MIRROR_CAP:]
            tmp = self._mirror_path(cid) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
            os.replace(tmp, self._mirror_path(cid))

    def _append_text(self, qid, folder, m):
        """纯文本帖落 posts.md（[mid] 头去重）。"""
        seen = self._text_seen.get(qid)
        if seen is None:
            seen = set()
            try:
                with open(os.path.join(folder, "posts.md"), encoding="utf-8") as f:
                    seen |= {int(x) for x in re.findall(r"^\[(\d+)\]", f.read(), re.M)}
            except (OSError, UnicodeDecodeError, ValueError):
                pass
            self._text_seen[qid] = seen
        if m.id in seen:
            return
        seen.add(m.id)
        os.makedirs(folder, exist_ok=True)
        try:
            dt = m.date.strftime("%Y-%m-%d %H:%M")
        except Exception:
            dt = ""
        with open(os.path.join(folder, "posts.md"), "a", encoding="utf-8") as f:
            f.write("[%d] %s\n%s\n\n" % (m.id, dt, _txt(getattr(m, "text", None))[:500]))
        self.journal.bump(qid, "texts")


def _fmt_sz(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d%s" if u == "B" else "%.1f%s") % (n, u)
        n /= 1024.0
