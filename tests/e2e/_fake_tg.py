# -*- coding: utf-8 -*-
"""_fake_tg.py — 真实服务 E2E / soak 用的假 Telegram 世界（经 TGVIEW_CONNECT=_fake_tg:connect 注入）。

脚本化数据（固定、确定性）：
  - 会话：频道 大大(9001)、VIP(9002)，各有 main 流 2 页（每页 60 条：文本/图片/视频混合）+ 2 个话题各 30 条
  - 行为：get_messages 分页（offset_id 往旧翻）、GetRepliesRequest 话题翻页、get_dialogs、GetDialogFiltersRequest、
    GetForumTopicsRequest、GetFullChannelRequest、download_media（按声明 size 落盘）、_iter_download（document 分片）
  - 记录：每次 RPC 追加到 $TGVIEW_CACHE/fake_calls.jsonl（E2E 用它断言"不重扫/不重下"）
用法（子进程）：PYTHONPATH 含本目录；TGVIEW_CONNECT="_fake_tg:connect"
"""
import json
import os
import time
import types
from datetime import datetime, timedelta

CHANNELS = {
    9001: {"title": "大大", "pages": 2, "topics": [101, 102]},
    9002: {"title": "VIP", "pages": 2, "topics": [201, 202]},
}
PAGE = 60
TOPIC_N = 30
FOLDER_TITLES = {"大大": 1, "VIP": 2}
_IMG = 120 * 1024
_VID = 400 * 1024


def _jpeg_bytes(size):
    """JPEG 签名头（_sniff_ext 认 .jpg），余下补零到 size。"""
    buf = bytearray(size)
    buf[0:3] = b"\xff\xd8\xff"
    return bytes(buf)


def _mp4_bytes(size):
    """最小 MP4 ftyp box（head[4:8]=b"ftyp"，_sniff_ext 认 .mp4），余下补零到 size。"""
    buf = bytearray(size)
    buf[0:4] = (24).to_bytes(4, "big")
    buf[4:8] = b"ftyp"
    buf[8:12] = b"isom"
    return bytes(buf)


def _calls_path():
    return os.path.join(os.environ.get("TGVIEW_CACHE", "."), "fake_calls.jsonl")


def _rec(name, **kw):
    try:
        with open(_calls_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "name": name, **kw}, ensure_ascii=False) + "\n")
    except Exception:
        pass


class _Photo:
    def __init__(self, size):
        self.sizes = [types.SimpleNamespace(size=size, width=100, height=100)]


class _Video:
    def __init__(self, size, duration):
        self.size = size
        self.duration = duration
        self.width = 640
        self.height = 360


class _Msg:
    def __init__(self, cid, mid, kind, text=""):
        self.id = mid
        self.peer_id = ("peer", cid)
        self.text = text or ("消息 %s" % mid)
        self.date = datetime(2026, 12, 1) + timedelta(seconds=mid)
        self.views = None
        self.grouped_id = None
        self.reply_to = None
        if kind == "img":
            self.media = type("MessageMediaPhoto", (), {})()
            self.media.photo = _Photo(_IMG)
        elif kind == "vid":
            self.media = type("MessageMediaVideo", (), {})()
            self.media.video = _Video(_VID, 900)
        else:
            self.media = None


def _kind(i):
    return "img" if i % 3 == 0 else ("vid" if i % 5 == 0 else "txt")


def _world():
    """{(cid, scope): [msgs 旧→新]}，scope="main" 或 topic id。"""
    w = {}
    for cid, c in CHANNELS.items():
        w[(cid, "main")] = [_Msg(cid, 1000 + i, _kind(i)) for i in range(PAGE * c["pages"])]
        for t in c["topics"]:
            w[(cid, t)] = [_Msg(cid, t * 1000 + i, _kind(i + 1)) for i in range(TOPIC_N)]
    return w


WORLD = _world()


class FakeTG:
    def __init__(self, road):
        self.road = road
        self.connected = True

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.connected = False

    # ---- 翻页 ----
    async def get_messages(self, peer, ids=None, limit=30, offset_id=None, max_id=None, min_id=None, reverse=False, **kw):
        cid = getattr(peer, "channel_id", None)
        _rec("get_messages", road=self.road, cid=cid, ids=ids, limit=limit, offset_id=offset_id, min_id=min_id)
        if ids is not None:
            lst = ids if isinstance(ids, list) else [ids]
            got = [self._by_id(cid, i) for i in lst]
            return got if isinstance(ids, list) else got[0]
        rows = [m for m in WORLD.get((cid, "main"), []) if (offset_id is None or m.id < offset_id)
                and (min_id is None or m.id > min_id)]
        if reverse:
            rows = rows[:limit]
        else:
            rows = sorted(rows, key=lambda m: -m.id)[:limit]
        return rows

    def _by_id(self, cid, mid):
        for (c, _s), rows in WORLD.items():
            if c == cid:
                for m in rows:
                    if m.id == mid:
                        return m
        return None

    async def __call__(self, request, *a, **k):
        name = type(request).__name__
        _rec("request", road=self.road, rpc=name)
        if name == "GetDialogFiltersRequest":
            return types.SimpleNamespace(filters=[
                types.SimpleNamespace(id=i, title=t, include_peers=[], exclude_peers=None)
                for t, i in FOLDER_TITLES.items()])
        if name == "GetForumTopicsRequest":
            cid = request.peer.channel_id
            return types.SimpleNamespace(topics=[types.SimpleNamespace(id=t, title="话题%d" % t, top_message=t, hidden=False)
                                                 for t in CHANNELS[cid]["topics"]])
        if name == "GetFullChannelRequest":
            return types.SimpleNamespace(full_chat=types.SimpleNamespace(participants_count=3, about="假频道"))
        if name == "GetRepliesRequest":
            cid = request.peer.channel_id
            rows = [m for m in WORLD.get((cid, request.msg_id), []) if (not request.max_id or m.id < request.max_id)]
            rows = sorted(rows, key=lambda m: -m.id)[:request.limit]
            return types.SimpleNamespace(messages=rows)
        if name == "GetDiscussionMessageRequest":
            return types.SimpleNamespace(msg=None)
        return types.SimpleNamespace()

    async def get_dialogs(self, limit=60):
        _rec("get_dialogs", road=self.road)
        out = []
        for cid, c in list(CHANNELS.items())[:limit]:
            e = types.SimpleNamespace(id=cid, title=c["title"])
            out.append(types.SimpleNamespace(entity=e, unread_count=0, pinned=False,
                                             message=types.SimpleNamespace(text="预览", media=None, date=datetime(2026, 12, 1))))
        return out

    async def get_entity(self, peer):
        cid = getattr(peer, "channel_id", None)
        return types.SimpleNamespace(id=cid, title=CHANNELS.get(cid, {}).get("title", "#%s" % cid))

    async def get_profile_photos(self, ent, limit=1):
        return []

    # ---- 下载 ----
    async def download_media(self, msg, file=None, **kw):
        _rec("download_media", road=self.road, mid=getattr(msg, "id", None))
        media = getattr(msg, "media", None)
        is_photo = type(media).__name__ == "MessageMediaPhoto"
        size = _IMG if is_photo else _VID
        await _sleep(0.01)
        with open(file, "wb") as f:
            # 写真签名头（而非全零）：download_media_unified 靠 _sniff_ext 嗅内容补扩展名，
            # 全零嗅不出 → 落成无扩展名文件，C5 视频缓存按 .mp4 统计就数不到。
            f.write(_jpeg_bytes(size) if is_photo else _mp4_bytes(size))
        return file

    async def _iter_download(self, location, offset=0, stride=262144, chunk_size=262144, request_size=262144,
                             file_size=0, msg_data=None, **kw):
        total = max(1, (file_size + chunk_size - 1) // chunk_size)
        i = offset // chunk_size
        step = max(1, stride // chunk_size)
        while i < total:
            n = min(chunk_size, file_size - i * chunk_size)
            yield b"\0" * n
            i += step


async def _sleep(s):
    import asyncio
    await asyncio.sleep(s)


async def connect(road):
    """TGVIEW_CONNECT 注入点：每路一个 FakeTG。"""
    _rec("connect", road=road)
    return FakeTG(road)
