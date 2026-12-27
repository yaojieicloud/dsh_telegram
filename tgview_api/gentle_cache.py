"""gentle_cache.py — 人肉节奏补抓 worker（tgview 的预抓子进程）

设计（2026-12-26 阿垚决策）：
- 频道串行：argv 给几个频道就按顺序啃几个，一次只碰一个
- 一个进程两条 lane：图片 lane（快，0.8-2s/条）+ 视频 lane（慢，3-8s/条 + 按体积加停）
- 视频只缓存 >10 分钟（duration>600）的；其余视频跳过
- 视频/图片都走 bulk 落盘套路（{mid}_{标题} 命名进 bulk 目录），下完自动进 bulk 索引
- 每条之间随机睡；翻页停 2-5s；FloodWait 按 Telegram 给的秒数退让，连续两次全局停 10 分钟
- 断点续跑：目标文件已存在（size>0）就跳过
- 监控：D:\\dsh-tgview-cache\\gentle-status.json 实时写；停止：放 gentle-stop 文件

用法：python gentle_cache.py <cid> [cid2 ...]
"""
import asyncio
import glob
import json
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.abspath(
    os.environ.get("TGVIEW_CACHE") or os.path.join(HERE, "..", "cache")
)
BULK_ROOT = os.path.join(CACHE, "bulk")
STATUS = os.path.join(CACHE, "gentle-status.json")
STOP_FILE = os.path.join(CACHE, "gentle-stop")
LOG = os.path.join(CACHE, "gentle-cache.log")
SESSION = r"C:\Users\Yaojie\.dsh\skills\tg-download\session.txt"
VIDEO_MIN_SECONDS = 600

_img_lane: asyncio.Queue = asyncio.Queue()
_vid_lane: asyncio.Queue = asyncio.Queue()
_pause_until = [0.0]
_flood_streak = [0]
_stats = {"imgs_done": 0, "vids_done": 0, "vids_skipped_short": 0,
          "imgs_skip": 0, "other_skip": 0, "pages": 0}


def log(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def stopped():
    return os.path.exists(STOP_FILE)


def write_status(cid, extra=None):
    st = {"cid": cid, "ts": time.time(),
          "pause_until": _pause_until[0], **_stats}
    if extra:
        st.update(extra)
    try:
        tmp = STATUS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATUS)
    except OSError:
        pass


def sanitize(s, n):
    import re
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (s or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:n] if s else "") or "untitled"


def detect_proxy():
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
        if enable and server:
            part = str(server).split(";")[0]
            if "=" in part:
                part = part.split("=")[-1]
            host, _, port = part.rpartition(":")
            if host and port.isdigit():
                return ("socks5", host, int(port), True)
    except Exception:
        pass
    return None


def _bulk_folder(cid, title, topic_label):
    folder = os.path.join(BULK_ROOT, sanitize(title, 60),
                          topic_label or "00_主消息流")
    os.makedirs(folder, exist_ok=True)
    return folder


def _existing(base):
    return bool([p for p in glob.glob(base + ".*") if os.path.getsize(p) > 0])


def _msg_title(m, fallback):
    t = (m.text or "") if isinstance(m.text, str) else ""
    line = t.strip().splitlines()[0] if t.strip() else ""
    return sanitize(line or fallback, 80)


async def _pace(lo, hi):
    """全局暂停 + 随机睡，模拟人手速"""
    while _pause_until[0] > time.time():
        await asyncio.sleep(1)
    await asyncio.sleep(random.uniform(lo, hi))


async def _guarded(coro_fn):
    """跑一个 RPC；FloodWait 退让，连续两次全局停 10 分钟"""
    try:
        return await coro_fn()
    except Exception as exc:
        name = type(exc).__name__
        if name == "FloodWaitError":
            wait = int(getattr(exc, "value", 0) or 0) + random.randint(1, 3)
            _flood_streak[0] += 1
            if _flood_streak[0] >= 2:
                _pause_until[0] = time.time() + 600
                _flood_streak[0] = 0
                log("[flood] 连续退让，全局暂停 10 分钟")
            log("[flood] FloodWait %ss，退让" % wait)
            await asyncio.sleep(wait)
            return await coro_fn()
        raise


async def lane_images(client, cid, title):
    while True:
        item = await _img_lane.get()
        if item is None:
            _img_lane.task_done()
            return
        m, base = item
        try:
            if stopped():
                # 放弃剩余：把队列里剩下的都标记完成，join 才收得了尾
                while not _img_lane.empty():
                    try:
                        _img_lane.get_nowait()
                        _img_lane.task_done()
                    except Exception:
                        break
                return
            if not _existing(base):
                await _pace(0.8, 2.0)
                await _guarded(lambda: client.download_media(m, file=base))
                _stats["imgs_done"] += 1
        except Exception as exc:
            log("[img] mid=%s 失败: %s" % (m.id, type(exc).__name__))
            _stats["imgs_skip"] += 1
        finally:
            write_status(cid, {"title": title})
            _img_lane.task_done()


async def lane_videos(client, cid, title):
    while True:
        item = await _vid_lane.get()
        if item is None:
            _vid_lane.task_done()
            return
        m, base = item
        try:
            if stopped():
                while not _vid_lane.empty():
                    try:
                        _vid_lane.get_nowait()
                        _vid_lane.task_done()
                    except Exception:
                        break
                return
            if not _existing(base):
                await _pace(3.0, 8.0)
                p = await _guarded(lambda: client.download_media(m, file=base))
                sz = os.path.getsize(p) if p else 0
                _stats["vids_done"] += 1
                # 大文件下完再加停，别连着压链路
                if sz > 10 * 1024 * 1024:
                    await asyncio.sleep(min(15.0, sz / (10 * 1024 * 1024)))
                log("[vid] mid=%s 完成 %.1fMB" % (m.id, sz / 1048576))
        except Exception as exc:
            log("[vid] mid=%s 失败: %s" % (m.id, type(exc).__name__))
        finally:
            write_status(cid, {"title": title})
            _vid_lane.task_done()


def _classify(m):
    """返回 ('img'|'vid'|None, reason)"""
    md = getattr(m, "media", None)
    if md is None:
        return None, "nomedia"
    kind = type(md).__name__
    if kind == "MessageMediaPhoto":
        return "img", ""
    if kind == "MessageMediaVideo":
        dur = getattr(getattr(md, "video", None), "duration", None)
        if dur is None:
            return None, "vid_nodur"
        if dur > VIDEO_MIN_SECONDS:
            return "vid", ""
        _stats["vids_skipped_short"] += 1
        return None, "vid_short"
    if kind in ("MessageMediaDocument", "MessageMediaWebPage"):
        return None, "doc"
    return None, "other:" + kind


async def walk_and_dispatch(client, cid, title, topic_id, label):
    """一个 lane 范围（主消息流或一个分组）：逐页取消息、分类、入队"""
    folder = _bulk_folder(cid, title, label)
    after = None
    while not stopped():
        if after:
            msgs = await _guarded(lambda: client.get_messages(
                __import__("telethon").tl.types.PeerChannel(cid),
                min_id=after, limit=100, reverse=True))
        else:
            msgs = await _guarded(lambda: client.get_messages(
                __import__("telethon").tl.types.PeerChannel(cid),
                limit=100, reverse=True))
        msgs = list(msgs or [])
        _stats["pages"] += 1
        if not msgs:
            break
        for m in msgs:
            lane, reason = _classify(m)
            base = os.path.join(folder, "%s_%s" % (m.id, _msg_title(m, label)))
            if lane == "img":
                _img_lane.put_nowait((m, base))
            elif lane == "vid":
                _vid_lane.put_nowait((m, base))
            else:
                if reason not in ("nomedia",):
                    _stats["other_skip"] += 1
        write_status(cid, {"title": title, "scope": label})
        after = msgs[-1].id
        await _pace(2.0, 5.0)


async def drain(queues):
    await asyncio.gather(*[q.join() for q in queues])


async def run_channel(cid, title):
    log("[start] cid=%s %s" % (cid, title))
    write_status(cid, {"title": title, "phase": "main"})
    imgs = asyncio.create_task(lane_images(_client, cid, title))
    vids = asyncio.create_task(lane_videos(_client, cid, title))
    try:
        await walk_and_dispatch(_client, cid, title, None, "00_主消息流")
        # 分组（论坛频道才有）
        from telethon.tl.types import PeerChannel
        from telethon.tl.functions.channels import GetForumTopicsRequest
        try:
            ft = await _guarded(lambda: _client(GetForumTopicsRequest(
                peer=PeerChannel(cid), offset_date=None, offset_id=0,
                offset_topic=0, limit=100)))
            for t in (getattr(ft, "topics", None) or []):
                if getattr(t, "hidden", False) or stopped():
                    continue
                label = "topic%d" % t.id
                log("[topic] %s %s" % (t.id, t.title))
                write_status(cid, {"title": title, "phase": "topic", "topic": t.id})
                await walk_and_dispatch_topic(_client, cid, title, t.id, label)
        except Exception as exc:
            log("[topic] 无分组或失败: %s" % type(exc).__name__)
        for q in (_img_lane, _vid_lane):
            await q.join()
    finally:
        _img_lane.put_nowait(None)
        _vid_lane.put_nowait(None)
        await asyncio.gather(imgs, vids, return_exceptions=True)
    write_status(cid, {"title": title, "phase": "done"})
    log("[done] cid=%s %s 图=%s 视频=%s 短视频跳过=%s" % (
        cid, title, _stats["imgs_done"], _stats["vids_done"],
        _stats["vids_skipped_short"]))


async def walk_and_dispatch_topic(client, cid, title, topic_id, label):
    """分组消息：GetReplies 反向翻页"""
    from telethon.tl.types import PeerChannel
    from telethon.tl.functions.messages import GetRepliesRequest
    folder = _bulk_folder(cid, title, label)
    offset = 0
    while not stopped():
        kw = {"offset_id": offset, "offset_date": None, "add_offset": 0,
              "max_id": offset if offset else 0, "min_id": 0, "hash": 0, "limit": 100}
        try:
            res = await _guarded(lambda: client(
                GetRepliesRequest(peer=PeerChannel(cid), msg_id=topic_id, **kw)))
        except Exception:
            return
        page = list(res.messages or [])
        _stats["pages"] += 1
        if not page:
            return
        page.reverse()
        for m in page:
            lane, _reason = _classify(m)
            base = os.path.join(folder, "%s_%s" % (m.id, _msg_title(m, label)))
            if lane == "img":
                _img_lane.put_nowait((m, base))
            elif lane == "vid":
                _vid_lane.put_nowait((m, base))
        write_status(cid, {"title": title, "phase": "topic", "topic": topic_id})
        offset = page[0].id
        if len(page) < 100:
            return
        await _pace(2.0, 5.0)


_client = None


async def main():
    global _client
    from opentele2.tl import TelegramClient as OpenteleClient
    from opentele2.api import API
    from telethon.sessions import StringSession
    with open(SESSION, "r", encoding="utf-8") as f:
        s = f.read().strip()
    _client = OpenteleClient(StringSession(s), api=API.TelegramDesktop,
                             proxy=detect_proxy())
    await _client.connect()
    log("[connect] ok, channels=%s" % (sys.argv[1:],))
    titles = {}
    try:
        mir = json.load(open(os.path.join(CACHE, "mirror", "0.json"),
                             encoding="utf-8-sig"))
        for d in (mir.get("dialogs") or []):
            titles[int(d.get("id"))] = d.get("title") or ""
    except Exception:
        pass
    for cid_s in sys.argv[1:]:
        if stopped():
            break
        cid = int(cid_s)
        title = titles.get(cid) or str(cid)
        for k in list(_stats):
            if k != "pages":
                _stats[k] = 0
        await run_channel(cid, title)
    log("[exit] all done or stopped")


if __name__ == "__main__":
    asyncio.run(main())
