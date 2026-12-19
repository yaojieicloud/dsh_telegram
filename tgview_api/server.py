"""tgview_api — DSH Telegram 复刻插件的 host 侧只读桥接服务。

复用 tg-download 的登录态（session.txt）与系统代理探测，暴露 JSON 接口给 client.js：
  GET /filters                 分组列表
  GET /dialogs?folder=&limit=  会话列表（含未读/置顶）
  GET /channel?id=             频道信息
  GET /messages?id=&limit=&max_id=   消息流（分页用 max_id）
  GET /media?chat=&id=         拉媒体文件到缓存，返回 {path,size}
  GET /file?path=              读缓存文件字节（供 <img>/<video>）
  POST /download {chat,id,out} 下载到指定目录

纯读 + 下载，不含发送/回复/编辑/转发。绑定 127.0.0.1。
"""
import asyncio
import hashlib
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    GetRepliesRequest,
    GetDiscussionMessageRequest,
    GetForumTopicsRequest,
)
from telethon.tl.functions.channels import GetFullChannelRequest

PORT = 35999
HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_SESSION = r"C:\Users\Yaojie\.dsh\skills\tg-download\session.txt"
# 缓存根目录：env TGVIEW_CACHE 优先（宿主注入，默认落 D 盘不占 C）
CACHE = os.path.abspath(
    os.environ.get("TGVIEW_CACHE") or os.path.join(HERE, "..", "cache")
)
AVATARS = os.path.join(CACHE, "avatars")
STREAM_DIR = os.path.join(CACHE, "streams")
DOWNLOADS_JSON = os.path.join(CACHE, "downloads.json")
MIRROR_DIR = os.path.join(CACHE, "mirror")
# 流缓存 LRU 上限：超了按最旧淘汰（手动清理按钮也以此为准）
CACHE_CAP_BYTES = 200 * 1024 * 1024 * 1024


def _mirror_path(cid):
    return os.path.join(MIRROR_DIR, f"{cid}.json")


def _mirror_load(cid):
    try:
        with open(_mirror_path(cid), "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}


def _mirror_save(cid, obj):
    # 原子写：临时文件 + replace，并发写不撕坏 JSON
    os.makedirs(MIRROR_DIR, exist_ok=True)
    tmp = _mirror_path(cid) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, _mirror_path(cid))


def _dir_bytes(d, suffix=None, prefix=None):
    total, count = 0, 0
    try:
        for n in os.listdir(d):
            if suffix and not n.endswith(suffix):
                continue
            if prefix and not n.startswith(prefix):
                continue
            p = os.path.join(d, n)
            if os.path.isfile(p):
                total += os.path.getsize(p)
                count += 1
    except OSError:
        pass
    return total, count


_MEDIA_EXTS = ("", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4")


def _msg_size(msg):
    """消息媒体字节数（Video/Document/photo 各形状兼容）。"""
    md = getattr(msg, "media", None)
    if md is None:
        return 0
    v = getattr(md, "size", None)
    if v:
        try:
            return int(v)
        except Exception:
            pass
    for sub in ("video", "document"):
        o = getattr(md, sub, None)
        if o is not None:
            s = getattr(o, "size", None)
            if s:
                try:
                    return int(s)
                except Exception:
                    pass
    return 0


def _media_existing(cid, mid):
    """telethon 落盘会自动补扩展名；按候选扩展名找已缓存的原图/原片。"""
    base = os.path.join(CACHE, f"{cid}_{mid}")
    for ext in _MEDIA_EXTS:
        p = base + ext
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
    return None


def _cache_stats():
    s, sc = _dir_bytes(STREAM_DIR, ".mp4")
    t, tc = _dir_bytes(CACHE, prefix="th_")
    a, ac = _dir_bytes(AVATARS)
    root_all, root_n = _dir_bytes(CACHE)
    media_b = root_all - t
    media_n = root_n - tc
    return {
        "streams": {"bytes": s, "count": sc},
        "thumbs": {"bytes": t, "count": tc},
        "media": {"bytes": media_b, "count": media_n},
        "avatars": {"bytes": ac and a or 0, "count": ac},
        "mirror": {"bytes": _dir_bytes(MIRROR_DIR, ".json")[0], "count": _dir_bytes(MIRROR_DIR, ".json")[1]},
        "capBytes": CACHE_CAP_BYTES,
    }


# stats 10 秒缓存：翻页 job 多时 GIL 紧，端点别现算现等
_STATS_MEM = {"t": 0.0, "v": None}


def _cache_stats_cached():
    now = _time.time()
    if _STATS_MEM["v"] is None or now - _STATS_MEM["t"] > 60:
        _STATS_MEM["v"] = _cache_stats()
        _STATS_MEM["t"] = now
    return _STATS_MEM["v"]


# 并发翻页 job 上限：别让 58 个 job 一起挤主 loop 和 GIL
_PF_SEM = threading.Semaphore(4)


def _evict_streams_to_cap():
    """LRU：最旧的流缓存先删，直到总量低于上限。返回删除数。"""
    try:
        files = sorted(
            (os.path.join(STREAM_DIR, n) for n in os.listdir(STREAM_DIR) if n.endswith(".mp4")),
            key=lambda p: os.path.getmtime(p),
        )
    except OSError:
        return 0
    total = _cache_stats()["streams"]["bytes"]
    removed = 0
    for p in files:
        if total <= CACHE_CAP_BYTES:
            break
        try:
            sz = os.path.getsize(p)
            os.remove(p)
            for suf in (".meta", ".part"):
                try:
                    os.remove(p + suf)
                except OSError:
                    pass
            total -= sz
            removed += 1
        except OSError:
            pass
    return removed


# ---- 缓存范围：勾选哪些分组才落缓存（镜像/流/缩略图写入受控） ----
SCOPE_JSON = os.path.join(CACHE, "scope.json")
DEFAULT_SCOPE_TITLES = ["大大", "VIP", "乱乱"]
_SCOPE_MEM = {"t": 0.0, "filters": None}


def _scope_ids():
    """用户勾选的分组 id 列表；没配置过返回 None（走默认标题匹配）。"""
    try:
        with open(SCOPE_JSON, "r", encoding="utf-8-sig") as f:
            ids = json.load(f)
        if isinstance(ids, list):
            return [str(i) for i in ids]
    except Exception:
        pass
    return None


def _client_filters(client):
    now = _time.time()
    if _SCOPE_MEM["filters"] is None or now - _SCOPE_MEM["t"] > 60:
        try:
            _SCOPE_MEM["filters"] = call(client(GetDialogFiltersRequest()), 30)
            _SCOPE_MEM["t"] = now
        except Exception:
            pass
    return _SCOPE_MEM["filters"]


def _scope_effective_ids(client):
    ids = _scope_ids()
    if ids is not None:
        return ids
    f = _client_filters(client)
    ids = []
    for x in ((f.filters if f else []) or []):
        ti = txt(getattr(x, "title", None))
        if ti in DEFAULT_SCOPE_TITLES and getattr(x, "id", None) is not None:
            ids.append(str(x.id))
    return ids


def _chat_in_scope(client, cid):
    ids = _scope_effective_ids(client)
    if "all" in ids:
        return True
    f = _client_filters(client)
    for x in ((f.filters if f else []) or []):
        if str(getattr(x, "id", None)) in ids:
            if cid in peer_ids(getattr(x, "include_peers", None)):
                return True
    return False

# ---- 下载任务队列 ----
import queue as _queue
import time as _time

TASKS = {}
_q = _queue.Queue()


def _save_tasks():
    os.makedirs(CACHE, exist_ok=True)
    with open(DOWNLOADS_JSON, "w", encoding="utf-8") as f:
        json.dump(list(TASKS.values()), f, ensure_ascii=False)


def _load_tasks():
    try:
        with open(DOWNLOADS_JSON, "r", encoding="utf-8") as f:
            for t in json.load(f):
                st = t.get("status")
                if st == "downloading":
                    t["status"] = "error"
                    t["message"] = "重启中断"
                elif st == "queued":
                    t["status"] = "queued"
                    _q.put(t["id"])
                TASKS[t["id"]] = t
    except Exception:
        pass


WORKERS = 5
_PREFETCH = {}
_PQ_LOCK = threading.Lock()
_MIRROR_LOCK = threading.Lock()


def _pf_state(cid):
    with _PQ_LOCK:
        st = _PREFETCH.get(cid)
        return dict(st) if st else None


def _pf_update(cid, **kw):
    with _PQ_LOCK:
        st = _PREFETCH.setdefault(
            cid,
            {"state": "running", "msgs": 0, "imgs": 0, "imgsDone": 0, "started": _time.time()},
        )
        st.update(kw)
        return dict(st)


def _maybe_prefetch(client, cid, force=False):
    """范围内频道打开后自动预抓（文字+图片），6 小时内不重复。"""
    st = _pf_state(cid)
    if st and st.get("state") == "running":
        return
    if not force:
        mir = _mirror_load(cid)
        last = float(mir.get("_pf_ts") or 0)
        if _time.time() - last < 6 * 3600:
            return
    threading.Thread(target=_pf_job, args=(cid,), daemon=True).start()


def _pf_job(cid):
    """逐页翻全量消息写镜像；图片消息入并行队列落缓存。"""
    _PF_SEM.acquire()
    try:
        cl = get_client()
        before = None
        total = 0
        imgs = 0
        while total < 3000:
            kw = {"limit": 100}
            if before:
                kw["offset_id"] = before
                kw["max_id"] = before
            msgs = []
            for _try in range(2):
                try:
                    msgs = list(call(cl.get_messages(PeerChannel(cid), **kw), 120) or [])
                    break
                except Exception:
                    if _try == 1:
                        raise
                    _time.sleep(3)
            if not msgs:
                break
            rows = [msg_row(m, None) for m in msgs]
            with _MIRROR_LOCK:
                mir = _mirror_load(cid)
                store = mir.setdefault("msgs", {})
                old = {r["id"]: r for r in (store.get("all") or [])}
                for r in rows:
                    old[r["id"]] = r
                store["all"] = [old[k] for k in sorted(old)][-3000:]
                mir["msgs"] = store
                mir["_pf_ts"] = _time.time()
                _mirror_save(cid, mir)
            total += len(rows)
            page_imgs = []
            for m in msgs:
                media = getattr(m, "media", None)
                mk = type(media).__name__ if media is not None else ""
                if mk == "MessageMediaPhoto":
                    if not _media_existing(cid, m.id):
                        page_imgs.append(m.id)
            imgs += len(page_imgs)
            _pf_update(cid, msgs=total, imgs=imgs)
            for mid in page_imgs:
                _q.put({"kind": "pfimg", "chat": cid, "mid": mid})
            before = min(m.id for m in msgs)
            if len(msgs) < 100:
                break
        _pf_update(cid, state="done", doneTs=_time.time())
    except Exception as exc:
        _pf_update(cid, state="error", message=f"{type(exc).__name}: {exc}"[:200])
    finally:
        _PF_SEM.release()


_PFV = {}


def _pfv_state(cid):
    with _PQ_LOCK:
        st = _PFV.get(cid)
        return dict(st) if st else None


def _pfv_update(cid, **kw):
    with _PQ_LOCK:
        st = _PFV.setdefault(
            cid, {"state": "running", "msgs": 0, "vids": 0, "vidsDone": 0, "started": _time.time()}
        )
        st.update(kw)
        return dict(st)


def _pfjob_videos(cid):
    """整群视频预抓：翻全量消息，视频消息入并行队列落缓存。"""
    _PF_SEM.acquire()
    try:
        cl = get_client()
        before = None
        total = 0
        vids = 0
        while total < 3000:
            kw = {"limit": 100}
            if before:
                kw["offset_id"] = before
                kw["max_id"] = before
            msgs = []
            for _try in range(2):
                try:
                    msgs = list(call(cl.get_messages(PeerChannel(cid), **kw), 120) or [])
                    break
                except Exception:
                    if _try == 1:
                        raise
                    _time.sleep(3)
            if not msgs:
                break
            total += len(msgs)
            page = []
            for m in msgs:
                media = getattr(m, "media", None)
                mk = type(media).__name__ if media is not None else ""
                is_vid = mk == "MessageMediaVideo"
                if not is_vid and mk == "MessageMediaDocument":
                    is_vid = (getattr(media.document, "mime_type", "") or "").startswith("video/")
                if is_vid and not _media_existing(cid, m.id):
                    page.append(m.id)
            vids += len(page)
            _pfv_update(cid, msgs=total, vids=vids)
            for mid in page:
                _q.put({"kind": "pfvid", "chat": cid, "mid": mid})
            before = min(m.id for m in msgs)
            if len(msgs) < 100:
                break
        _pfv_update(cid, state="done", doneTs=_time.time())
    except Exception as exc:
        _pfv_update(cid, state="error", message=f"{type(exc).__name}: {exc}"[:200])
    finally:
        _PF_SEM.release()


_WLOG = os.path.join(CACHE, "worker-log.txt")
# 被看门狗踢掉的 mid：{tries, kind}；tries<3 自愈线程会重新排队，3 次封顶不再试
_SKIP = {}
# 视频熔断：节点掐大传输时连卡 3 次就暂停视频队列 10 分钟，别空转烧队列
_VPAUSE = {"until": 0.0, "fails": 0}


def _wlog(msg):
    try:
        with open(_WLOG, "a", encoding="utf-8") as f:
            f.write(_time.strftime("%H:%M:%S ") + f"w{threading.get_ident() % 1000} " + msg + "\n")
    except OSError:
        pass


async def _worker_main():
    """独立连接 worker：自有 loop + 自有 telethon client，5 路真并行。"""
    from opentele2.tl import TelegramClient as OpenteleClient
    from opentele2.api import API

    with open(SKILL_SESSION, "r", encoding="utf-8") as f:
        s = f.read().strip()
    cl = OpenteleClient(StringSession(s), api=API.TelegramDesktop, proxy=detect_proxy())
    await cl.connect()
    while True:
        t = await asyncio.to_thread(_q.get)
        kind = t.get("kind")
        task = None
        _sk = _SKIP.get((t.get("chat"), t.get("mid")))
        if kind in ("pfimg", "pfvid") and _sk and _sk.get("tries", 0) >= 3:
            _q.task_done()
            continue
        if kind == "pfvid" and _time.time() < _VPAUSE["until"]:
            _q.task_done()
            continue
        _wlog(f"start {kind} {t.get('chat')}_{t.get('mid')}")
        try:
            if kind in ("pfimg", "pfvid"):
                cid, mid = t.get("chat"), t.get("mid")
                p = os.path.join(CACHE, f"{cid}_{mid}")
                ok = True
                try:
                    if not _media_existing(cid, mid):
                        _wlog(f"  getmsg {cid}_{mid}")
                        msg = await cl.get_messages(PeerChannel(cid), ids=mid)
                        _wlog(f"  msg ok {cid}_{mid}")
                        # 看门狗：传输中断连（120s 无字节动静）就取消换下一个；总上限 40 分钟
                        fut = asyncio.ensure_future(cl.download_media(msg, file=p))
                        last = -1
                        idle = 0
                        cancelled = False
                        while not fut.done():
                            await asyncio.sleep(10)
                            try:
                                sz = os.path.getsize(p)
                            except OSError:
                                sz = 0
                            if sz == last:
                                idle += 10
                            else:
                                idle = 0
                                last = sz
                            if idle >= 120:
                                _wlog(f"  idle-skip {kind} {cid}_{mid} sz={sz}")
                                _e = _SKIP.get((cid, mid)) or {}
                                _SKIP[(cid, mid)] = {"kind": kind, "tries": _e.get("tries", 0) + 1}
                                if kind == "pfvid":
                                    _VPAUSE["fails"] += 1
                                    if _VPAUSE["fails"] >= 3:
                                        _VPAUSE["until"] = _time.time() + 600
                                        _VPAUSE["fails"] = 0
                                        _wlog("  video queue paused 600s (node throttling big transfers)")
                                fut.cancel()
                                cancelled = True
                                ok = False
                                # 不重连不 wait：cancel 对卡死协程不生效，wait 它等于陪葬 worker
                                try:
                                    if os.path.exists(p):
                                        os.remove(p)
                                except OSError:
                                    pass
                                break
                        # 总上限按文件体量估（300KB/s 假设），地板 10 分钟天花板 40 分钟
                        if not cancelled:
                            _cap = int(min(2400, max(600, _msg_size(msg) / 300000))) if _msg_size(msg) else 600
                            await asyncio.wait_for(fut, _cap)
                except Exception:
                    ok = False
                    try:
                        if os.path.exists(p):
                            os.remove(p)  # 残件别留着冒充缓存
                    except OSError:
                        pass
                if ok:
                    _wlog(f"  done {kind} {cid}_{mid}")
                    if kind == "pfvid":
                        _VPAUSE["fails"] = 0
                    if kind == "pfvid":
                        st = _pfv_state(cid) or {}
                        _pfv_update(cid, vidsDone=(st.get("vidsDone") or 0) + 1)
                    else:
                        st = _pf_state(cid) or {}
                        _pf_update(cid, imgsDone=(st.get("imgsDone") or 0) + 1)
                else:
                    _wlog(f"  fail {cid}_{mid}")
            else:
                task = TASKS.get(t["id"])
                if not task:
                    continue
                task["status"] = "downloading"
                task["progress"] = 0
                _save_tasks()
                msg = await cl.get_messages(PeerChannel(task["chat"]), ids=task["mid"])
                out = task.get("out") or CACHE
                os.makedirs(out, exist_ok=True)
                target = os.path.join(out, task["name"])

                def cb(cur, total, _t=task):
                    _t["done"] = cur
                    _t["total"] = total
                    _t["progress"] = (cur / total) if total else 0

                path = await cl.download_media(msg, file=target, progress_callback=cb)
                task["status"] = "done"
                task["path"] = path
                task["size"] = os.path.getsize(path)
                task["progress"] = 1
                task["message"] = ""
        except Exception as exc:
            _wlog(f"  exc {t.get('chat')}_{t.get('mid')} {type(exc).__name}: {exc}"[:160])
            if task is not None:
                task["status"] = "error"
                task["message"] = f"{type(exc).__name}: {exc}"[:200]
        finally:
            if task is not None:
                _save_tasks()
            _q.task_done()


def _self_heal():
    """熔断窗口过且队列空时，把 tries<3 的被跳过任务重新排队（省手动重 kick）。"""
    while True:
        _time.sleep(600)
        try:
            if _time.time() < _VPAUSE["until"]:
                continue
            if _q.qsize() > 0:
                continue
            for (cid, mid), v in list(_SKIP.items()):
                if v.get("tries", 0) >= 3:
                    continue
                _q.put({"kind": v.get("kind", "pfvid"), "chat": cid, "mid": mid})
                _wlog(f"  heal requeue {cid}_{mid} try={v.get('tries', 0) + 1}")
        except Exception:
            pass


threading.Thread(target=_self_heal, daemon=True).start()


def _worker():
    asyncio.run(_worker_main())


for _i in range(WORKERS):
    threading.Thread(target=_worker, daemon=True).start()
_load_tasks()
try:
    _evict_streams_to_cap()
except Exception:
    pass


def _find_vlc():
    """找 VLC 可执行文件：PATH → 常见安装目录 → 注册表。"""
    import shutil

    w = shutil.which("vlc")
    if w:
        return w
    for c in (
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ):
        if os.path.exists(c):
            return c
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for root in (r"SOFTWARE\VideoLAN\VLC", r"SOFTWARE\WOW6432Node\VideoLAN\VLC"):
                try:
                    k = winreg.OpenKey(hive, root)
                    v, _ = winreg.QueryValueEx(k, "")
                    k.Close()
                    p = os.path.join(v, "vlc.exe")
                    if os.path.exists(p):
                        return p
                except OSError:
                    continue
    except Exception:
        pass
    return None

_loop = asyncio.new_event_loop()


def _run_loop():
    asyncio.set_event_loop(_loop)
    _loop.run_forever()


threading.Thread(target=_run_loop, daemon=True).start()

_client = None


def detect_proxy():
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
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


def get_client():
    global _client
    if _client is not None:
        return _client
    with open(SKILL_SESSION, "r", encoding="utf-8") as f:
        s = f.read().strip()
    from opentele2.tl import TelegramClient as OpenteleClient
    from opentele2.api import API

    _client = OpenteleClient(
        StringSession(s), api=API.TelegramDesktop, proxy=detect_proxy()
    )
    asyncio.run_coroutine_threadsafe(_client.connect(), _loop).result(60)
    return _client


def call(coro, timeout=90):
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


def avatar_color(seed):
    h = int(hashlib.md5(str(seed).encode()).hexdigest()[:6], 16) % 360
    return f"hsl({h}, 55%, 45%)"


def txt(v):
    """TextWithEntities / None / str 统一转纯字符串。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    inner = getattr(v, "text", None)
    return inner if isinstance(inner, str) else str(v)


def thumb_path(client, cid, mid, persist=True):
    """取消息缩略图（缓存优先）；无缩略图返回 None。"""
    os.makedirs(CACHE, exist_ok=True)
    target = os.path.join(CACHE, f"th_{cid}_{mid}.jpg" if persist else f"tmp_th_{cid}_{mid}.jpg")
    if persist and os.path.exists(target) and os.path.getsize(target) > 0:
        return target
    msg = call(client.get_messages(PeerChannel(cid), ids=mid))
    media = getattr(msg, "media", None)
    if media is None:
        return None
    idx = None
    if hasattr(media, "photo"):
        idx = len(media.photo.sizes) - 1
    elif hasattr(media, "document"):
        thumbs = getattr(media.document, "thumbs", None) or []
        idx = len(thumbs) - 1 if thumbs else None
    if idx is None or idx < 0:
        return None
    try:
        return call(client.download_media(msg, file=target, thumb=idx))
    except Exception:
        return None


def photo_size(photo):
    """PhotoSize 系列字段不一（PhotoSize/PhotoSizeProgressive/Empty），取最大字节数。"""
    best = 0
    for s in (getattr(photo, "sizes", None) or []):
        v = getattr(s, "size", None)
        if v is None:
            inner = getattr(s, "sizes", None)
            if inner:
                v = max(inner)
        best = max(best, v or 0)
    return best


def peer_ids(lst):
    """DialogFilter.include_peers / exclude_peers → 频道 id 列表（兼容多种元素形状）。"""
    out = []
    for p in (lst or []):
        if isinstance(p, int):
            out.append(p)
            continue
        v = getattr(p, "channel_id", None)
        if v is None:
            v = getattr(p, "peer_id", None)
        if v is None:
            inner = getattr(p, "peer", None)
            if inner is not None:
                v = getattr(inner, "channel_id", None) or getattr(inner, "peer_id", None)
        if v is not None:
            out.append(v)
    return out


def dialog_row(d):
    e = d.entity
    kind = type(e).__name__
    row = {
        "id": e.id,
        "title": txt(getattr(e, "title", None)) or (txt(getattr(e, "first_name", "")) if kind == "User" else "?"),
        "kind": kind,
        "unread": d.unread_count or 0,
        "pinned": bool(getattr(d, "pinned", False)),
        "color": avatar_color(e.id),
        "link": f"t.me/c/{e.id}" if kind == "Channel" else None,
    }
    # 官方会话行：第二行是最后消息预览，右上角是时间
    m = getattr(d, "message", None)
    if m is not None:
        row["preview"] = (txt(m.text)[:80] or ("[媒体]" if getattr(m, "media", None) else ""))
        row["time"] = m.date.isoformat() if m.date else None
    else:
        row["preview"] = ""
        row["time"] = None
    return row


def msg_row(m, quote_orig=None):
    row = {
        "id": m.id,
        "date": m.date.isoformat() if m.date else None,
        "text": txt(m.text)[:500],
        "views": getattr(m, "views", None),
        "media": None,
        "quote": None,
        "gid": getattr(m, "grouped_id", None),
    }
    # MessageReplies.replies 才是评论计数（int），comments 是 bool 标志位
    replies = getattr(m, "replies", None)
    if replies is not None:
        n = getattr(replies, "replies", None)
        if n:
            row["comments"] = n
    if m.media is not None:
        kind = type(m.media).__name__
        meta = {"kind": kind}
        if kind == "MessageMediaVideo":
            v = m.media.video
            meta.update({"mime": "video/mp4", "size": v.size, "duration": v.duration,
                         "w": v.width, "h": v.height})
        elif kind == "MessageMediaDocument":
            doc = m.media.document
            meta.update({"mime": doc.mime_type, "size": doc.size,
                         "name": getattr(doc, "attributes", None) and
                         next((a.file.name for a in doc.attributes
                               if hasattr(a, "file")), None)})
        elif kind == "MessageMediaPhoto":
            meta.update({"mime": "image/jpeg", "size": photo_size(m.media.photo)})
        row["media"] = meta
    if quote_orig is not None:
        row["quote"] = (txt(quote_orig.text) or "[媒体]")[:160]
    return row


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, data, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, p, mime):
        """带 Range 的本地文件服务（/file 与流缓存共用）。"""
        import shutil

        with open(p, "rb") as f:
            f.seek(0, 2)
            total = f.tell()
            f.seek(0)
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng[6:].split("-")[0] or 0)
                end = int(rng[6:].split("-")[1]) if "-" in rng[6:] and rng[6:].split("-")[1] else total - 1
                end = min(end, total - 1)
                self.send_response(206)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                f.seek(start)
                shutil.copyfileobj(f, self.wfile, 64 * 1024)
            else:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(total))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 64 * 1024)

    def do_OPTIONS(self):
        # 浏览器对带 JSON body 的 POST 先发 CORS 预检；不接就直接 Failed to fetch
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        client = get_client()
        try:
            if u.path == "/filters":
                f = call(client(GetDialogFiltersRequest()))
                rows = []
                for x in (f.filters or []):
                    # 内置项（DialogFilterDefault/SavedMessages）没有 id，跳过
                    if getattr(x, "id", None) is not None:
                        rows.append({
                            "id": x.id,
                            "title": txt(x.title),
                            "include": peer_ids(getattr(x, "include_peers", None)),
                            "exclude": peer_ids(getattr(x, "exclude_peers", None)),
                        })
                self._send(rows)
            elif u.path == "/dialogs":
                limit = int(q.get("limit", ["60"])[0])
                folder = q.get("folder", [None])[0]
                mir = _mirror_load(0)
                rows = mir.get("dialogs") or []
                try:
                    rows = [dialog_row(d) for d in call(client.get_dialogs(limit=limit))]
                    if folder:
                        f = call(client(GetDialogFiltersRequest()))
                        flt = next((x for x in (f.filters or [])
                                    if getattr(x, "id", None) is not None and str(x.id) == folder), None)
                        if flt is not None:
                            inc = set(peer_ids(getattr(flt, "include_peers", None)))
                            exc = set(peer_ids(getattr(flt, "exclude_peers", None)))
                            rows = [r for r in rows if r["id"] in inc and r["id"] not in exc]
                    mir["dialogs"] = rows
                    _mirror_save(0, mir)
                except Exception:
                    if not rows:
                        raise
                self._send(rows)
            elif u.path == "/channel":
                cid = int(q["id"][0])
                ent = call(client.get_entity(PeerChannel(cid)))
                full = call(client(GetFullChannelRequest(ent)))
                fc = full.full_chat
                self._send({"id": cid, "title": txt(ent.title),
                            "participants": getattr(fc, "participants_count", None),
                            "about": txt(getattr(fc, "about", ""))})
            elif u.path == "/messages":
                cid = int(q["id"][0])
                limit = int(q.get("limit", ["30"])[0])
                # 翻页取更早：telethon 的 _init 里 offset_id = max(offset_id, max_id)
                # 要求两者同为 int 或同为 None，故两个都传同一个值
                before = q.get("before_id", [None])[0]
                kw = {}
                if before:
                    v = int(before)
                    kw = {"offset_id": v, "max_id": v}

                topic = q.get("topic", [None])[0]

                async def _fetch():
                    if topic:
                        # 论坛话题消息：GetReplies 的 msg_id = 话题 id
                        tv = int(topic)
                        kw2 = {
                            "offset_id": 0,
                            "offset_date": None,
                            "add_offset": 0,
                            "max_id": 0,
                            "min_id": 0,
                            "hash": 0,
                            "limit": limit,
                        }
                        if before:
                            bv = int(before)
                            kw2["offset_id"] = bv
                            kw2["max_id"] = bv
                        try:
                            res = await client(
                                GetRepliesRequest(peer=PeerChannel(cid), msg_id=tv, **kw2)
                            )
                            msgs = list(res.messages or [])
                        except Exception:
                            # 话题号已失效（被删/过期）：交外层走镜像/空兜底，别 500
                            return (None, None)
                    else:
                        msgs = list(await client.get_messages(PeerChannel(cid), limit=limit, **kw))
                    # telethon 回的是新→旧；会话流要旧→新
                    msgs.reverse()

                    async def _quote(m):
                        rid = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
                        if not rid:
                            return None
                        try:
                            return await client.get_messages(m.peer_id, ids=rid)
                        except Exception:
                            return None

                    quotes = await asyncio.gather(*(_quote(m) for m in msgs))
                    return msgs, quotes

                mir = _mirror_load(cid)
                mkey = str(topic) if topic else "all"
                def _send_cached():
                    cached = (mir.get("msgs") or {}).get(mkey) or []
                    if not cached:
                        return False
                    rows2 = cached
                    if before:
                        rows2 = [r for r in rows2 if r["id"] < int(before)]
                    self._send(rows2[-limit:])
                    return True

                try:
                    msgs, quotes = call(_fetch(), 120)
                except Exception:
                    if _send_cached():
                        return
                    raise
                if msgs is None:
                    if _send_cached():
                        return
                    self._send([])
                    return
                rows = [msg_row(m, orig) for m, orig in zip(msgs, quotes)]
                if _chat_in_scope(client, cid):
                    store = mir.setdefault("msgs", {})
                    old = {r["id"]: r for r in (store.get(mkey) or [])}
                    for r in rows:
                        old[r["id"]] = r
                    store[mkey] = [old[k] for k in sorted(old)][-3000:]
                    mir["msgs"] = store
                    _mirror_save(cid, mir)
                    _maybe_prefetch(client, cid)
                self._send(rows)
            elif u.path == "/media":
                cid = int(q["chat"][0])
                mid = int(q["id"][0])
                os.makedirs(CACHE, exist_ok=True)
                path = _media_existing(cid, mid)
                if not path:
                    msg = call(client.get_messages(PeerChannel(cid), ids=mid))
                    path = call(client.download_media(msg, file=path))
                size = os.path.getsize(path)
                self._send({"path": path, "size": size})
            elif u.path == "/topics":
                cid = int(q["id"][0])
                mir = _mirror_load(cid)
                try:
                    ft = call(
                        client(
                            GetForumTopicsRequest(
                                peer=PeerChannel(cid), offset_date=None, offset_id=0, offset_topic=0, limit=100
                            )
                        ),
                        60,
                    )
                    rows = [
                        {
                            "id": t.id,
                            "title": txt(getattr(t, "title", None)) or f"话题 {t.id}",
                            "top_message": getattr(t, "top_message", None),
                        }
                        for t in (ft.topics or [])
                        if not getattr(t, "hidden", False)
                    ]
                    if _chat_in_scope(client, cid):
                        mir["topics"] = rows
                        _mirror_save(cid, mir)
                except Exception:
                    rows = mir.get("topics") or []
                    if not rows:
                        raise
                self._send(rows)
            elif u.path == "/downloads":
                self._send(sorted(TASKS.values(), key=lambda t: -t.get("created", 0)))
            elif u.path == "/cache/stats":
                self._send(_cache_stats_cached())
            elif u.path == "/prefetch":
                cid = int(q["chat"][0])
                self._send(_pf_state(cid) or {"state": "none"})
            elif u.path == "/prefetch/summary":
                with _PQ_LOCK:
                    vstates = [dict(v) for v in _PFV.values()]
                vtd = sum(v.get("vidsDone", 0) for v in vstates)
                vt = sum(v.get("vids", 0) for v in vstates)
                run = done = tm = ti = td = 0
                with _PQ_LOCK:
                    states = [dict(v) for v in _PREFETCH.values()]
                for st in states:
                    if st.get("state") == "running":
                        run += 1
                    if st.get("state") == "done":
                        done += 1
                    if st.get("state") in ("done", "running", "error"):
                        tm += st.get("msgs", 0)
                        ti += st.get("imgs", 0)
                        td += st.get("imgsDone", 0)
                self._send({"chats": len(states), "running": run, "done": done, "msgs": tm, "imgs": ti, "imgsDone": td,
                            "videos": {"done": vtd, "total": vt}})
            elif u.path == "/prefetch/videos":
                cid = int(q["chat"][0])
                self._send(_pfv_state(cid) or {"state": "none"})
            elif u.path == "/cache/scope":
                self._send({"ids": _scope_ids(), "defaultTitles": DEFAULT_SCOPE_TITLES})
            elif u.path == "/avatar":
                pid = int(q["id"][0])
                os.makedirs(AVATARS, exist_ok=True)
                target = os.path.join(AVATARS, f"{pid}.jpg")
                if not (os.path.exists(target) and os.path.getsize(target) > 0):
                    try:
                        ent = call(client.get_entity(PeerChannel(pid)), 30)
                        photos = call(client.get_profile_photos(ent, limit=1), 30)
                        if photos:
                            call(client.download_media(photos[0], file=target), 60)
                    except Exception:
                        pass
                if os.path.exists(target) and os.path.getsize(target) > 0:
                    with open(target, "rb") as f:
                        self._raw(f.read(), "image/jpeg")
                else:
                    self._send({"error": "no avatar"}, 404)
            elif u.path == "/thread":
                cid = int(q["id"][0])
                mid = int(q["mid"][0])

                async def _t():
                    ent = await client.get_entity(PeerChannel(cid))
                    post = await client.get_messages(PeerChannel(cid), ids=mid)
                    rr = getattr(post, "replies", None) if post is not None else None
                    if rr is None or not getattr(rr, "replies", None):
                        return None
                    linked = getattr(rr, "channel_id", None)
                    if not linked:
                        full = await client(GetFullChannelRequest(channel=ent))
                        linked = getattr(full.full_chat, "linked_chat_id", None)
                    if not linked:
                        return None
                    # 线程根 id：replies.max_id 是最新评论 id，取它的 reply_to 即根
                    root = None
                    last = getattr(rr, "max_id", None)
                    lent = None
                    try:
                        lent = await client.get_entity(PeerChannel(linked))
                    except Exception:
                        lent = None
                    peer = lent if lent is not None else PeerChannel(linked)
                    if last:
                        try:
                            cm = await client.get_messages(peer, ids=last)
                            if cm is not None:
                                rt = getattr(cm, "reply_to", None)
                                root = getattr(rt, "reply_to_msg_id", None)
                        except Exception:
                            root = None
                    if root is None:
                        dm = await client(GetDiscussionMessageRequest(
                            peer=PeerChannel(cid), msg_id=mid))
                        root = getattr(getattr(dm, "msg", None), "id", None)
                    if root is None:
                        return None
                    res = await client(
                        GetRepliesRequest(
                            peer=peer,
                            msg_id=root,
                            offset_id=0,
                            offset_date=None,
                            add_offset=0,
                            max_id=0,
                            min_id=0,
                            hash=0,
                            limit=100,
                        )
                    )
                    return linked, list(res.messages or [])

                mir = _mirror_load(cid)
                rows_out = None
                try:
                    got = call(_t(), 120)
                except Exception:
                    got = None
                if got:
                    linked, tmsgs = got
                    tmsgs.sort(key=lambda x: x.id)
                    rows_out = {"chat": linked, "rows": [msg_row(m) for m in tmsgs]}
                    if _chat_in_scope(client, cid):
                        store = mir.setdefault("threads", {})
                        store[str(mid)] = rows_out
                        mir["threads"] = store
                        _mirror_save(cid, mir)
                else:
                    rows_out = (mir.get("threads") or {}).get(str(mid))
                if not rows_out:
                    self._send({"error": "no discussion"}, 404)
                    return
                self._send(rows_out)
            elif u.path in ("/thumb", "/thumbimg"):
                cid = int(q["chat"][0])
                mid = int(q["id"][0])
                persist = _chat_in_scope(client, cid)
                path = thumb_path(client, cid, mid, persist)
                if not path:
                    self._send({"error": "no thumbnail"}, 404)
                    return
                try:
                    if u.path == "/thumb":
                        self._send({"path": path, "size": os.path.getsize(path)})
                    else:
                        with open(path, "rb") as f:
                            self._raw(f.read(), "image/jpeg")
                finally:
                    if not persist:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
            elif u.path == "/stream":
                cid = int(q["chat"][0])
                mid = int(q["id"][0])
                os.makedirs(STREAM_DIR, exist_ok=True)
                cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
                meta_path = cache_path + ".meta"
                # 预抓/下载落盘的原片也认：命中直接本地服务
                mp = _media_existing(cid, mid)
                if mp:
                    self._serve_file(mp, mime)
                    return
                # 缓存命中：直接本地盘服务，全程不碰网络——频道被封/链路断了也照播
                if os.path.exists(cache_path) and os.path.exists(meta_path):
                    try:
                        with open(meta_path, "r", encoding="utf-8-sig") as f:
                            meta = json.load(f)
                        if os.path.getsize(cache_path) == int(meta.get("size", -1)):
                            self._serve_file(cache_path, meta.get("mime") or "video/mp4")
                            return
                    except Exception:
                        pass
                msg = call(client.get_messages(PeerChannel(cid), ids=mid))
                media = getattr(msg, "media", None)
                mk = type(media).__name__ if media is not None else ""
                mime = "video/mp4"
                size = None
                # 注意 MessageMediaDocument 上 .video 是 bool 标志位，必须按类型名判
                if mk == "MessageMediaVideo":
                    size = media.video.size
                elif mk == "MessageMediaDocument":
                    mime = media.document.mime_type or "video/mp4"
                    size = media.document.size
                self.send_response(200)
                self.send_header("Content-Type", mime)
                if size:
                    self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                in_scope = _chat_in_scope(client, cid)
                part_path = cache_path + ".part"
                cf = open(part_path, "wb") if in_scope else None

                class _Pipe:
                    """telethon 逐块回调写进 HTTP 响应 = 渐进式流式播放；同步落盘做流缓存。"""

                    def __init__(self, handler):
                        self.h = handler

                    def write(self, data):
                        self.h.wfile.write(data)
                        self.h.wfile.flush()
                        if cf is not None:
                            cf.write(data)

                try:
                    call(client.download_media(msg, file=_Pipe(self)), timeout=900)
                    if cf is not None:
                        cf.close()
                        os.replace(part_path, cache_path)
                        with open(meta_path, "w", encoding="utf-8") as f:
                            json.dump({"size": os.path.getsize(cache_path), "mime": mime}, f)
                        try:
                            _evict_streams_to_cap()
                        except Exception:
                            pass
                except Exception:
                    try:
                        if cf is not None:
                            cf.close()
                    except Exception:
                        pass
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass
                return
            elif u.path == "/file":
                p = os.path.realpath(q["path"][0])
                allowed = p.startswith(CACHE) or any(
                    os.path.realpath(t.get("path") or "") == p
                    for t in TASKS.values()
                    if t.get("status") == "done" and t.get("path")
                )
                if not allowed:
                    self._send({"error": "path outside cache/downloads"}, 403)
                    return
                mime = "image/jpeg" if p.endswith((".jpg", ".jpeg", ".png")) else \
                    ("video/mp4" if p.endswith(".mp4") else "application/octet-stream")
                self._serve_file(p, mime)
                return
            else:
                self._send({"error": "unknown endpoint"}, 404)
        except Exception as exc:
            self._send({"error": f"{type(exc).__name__}: {exc}"[:300]}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        client = get_client()
        if u.path == "/download":
            cid, mid = int(body["chat"]), int(body["id"])
            out = body.get("out")
            key = f"{cid}_{mid}"
            existing = TASKS.get(key)
            if existing:
                st = existing.get("status")
                if st == "done" and os.path.exists(existing.get("path") or ""):
                    self._send({"task": existing})
                    return
                if st in ("queued", "downloading"):
                    self._send({"task": existing})
                    return
            msg = call(client.get_messages(PeerChannel(cid), ids=mid), 60)
            name = f"{key}.mp4"
            media = getattr(msg, "media", None)
            mk = type(media).__name__ if media is not None else ""
            if mk == "MessageMediaDocument":
                nm = next(
                    (a.file.name for a in (media.document.attributes or [])
                     if hasattr(a, "file")),
                    None,
                )
                if nm:
                    name = nm
            elif mk == "MessageMediaPhoto":
                name = f"{key}.jpg"
            t = {
                "id": key,
                "chat": cid,
                "mid": mid,
                "name": name,
                "out": out or "",
                "status": "queued",
                "progress": 0,
                "done": 0,
                "total": 0,
                "path": "",
                "size": 0,
                "message": "",
                "created": _time.time(),
            }
            TASKS[key] = t
            _save_tasks()
            _q.put(key)
            self._send({"task": t})
        elif u.path == "/cache/scope":
            ids = body.get("ids")
            if not isinstance(ids, list):
                self._send({"error": "ids list required"}, 400)
                return
            with open(SCOPE_JSON, "w", encoding="utf-8") as f:
                json.dump([str(i) for i in ids], f)
            self._send({"ok": True, "ids": [str(i) for i in ids]})
        elif u.path == "/cache/clean":
            mode = body.get("mode", "lru")
            if mode == "streams-all":
                removed = 0
                try:
                    for n in os.listdir(STREAM_DIR):
                        if n.endswith((".mp4", ".part", ".meta")):
                            try:
                                os.remove(os.path.join(STREAM_DIR, n))
                                removed += 1
                            except OSError:
                                pass
                except OSError:
                    pass
            elif mode == "age":
                days = float(body.get("days", 30))
                cutoff = _time.time() - days * 86400
                removed = 0
                try:
                    for n in os.listdir(STREAM_DIR):
                        if not n.endswith((".mp4", ".part", ".meta")):
                            continue
                        p = os.path.join(STREAM_DIR, n)
                        if os.path.getmtime(p) < cutoff:
                            try:
                                os.remove(p)
                                removed += 1
                            except OSError:
                                pass
                except OSError:
                    pass
            else:
                removed = _evict_streams_to_cap()
            self._send({"removed": removed, "stats": _cache_stats()})
        elif u.path == "/prefetch":
            if body.get("all"):
                kicked = []
                ds = call(client.get_dialogs(limit=200))
                n = 0
                for d in ds:
                    n += 1
                    rid = d.entity.id
                    if _chat_in_scope(client, rid):
                        _maybe_prefetch(client, rid, force=True)
                        kicked.append(rid)
                self._send({"kicked": kicked, "dialogs": n})
            else:
                cid = int(body.get("chat", 0))
                if cid:
                    _maybe_prefetch(client, cid, force=bool(body.get("force")))
                self._send({"ok": True, "state": _pf_state(cid) if cid else None})
            return
        elif u.path == "/prefetch/videos":
            cid = int(body.get("chat", 0))
            if cid:
                threading.Thread(target=_pfjob_videos, args=(cid,), daemon=True).start()
            self._send({"ok": True, "state": _pfv_state(cid) if cid else None})
        elif u.path == "/play":
            path = body.get("path")
            chat, mid = body.get("chat"), body.get("id")
            target, kind = None, ""
            if path and os.path.exists(path):
                target, kind = path, "file"
            elif chat and mid:
                t = TASKS.get(f"{chat}_{mid}")
                if t and t.get("status") == "done" and os.path.exists(t.get("path") or ""):
                    target, kind = t["path"], "file"
                else:
                    target, kind = f"http://127.0.0.1:{PORT}/stream?chat={chat}&id={mid}", "stream"
            if not target:
                self._send({"error": "nothing to play"}, 400)
                return
            if body.get("dry"):
                self._send({"dry": True, "kind": kind, "target": target})
                return
            vlc = _find_vlc()
            if not vlc:
                self._send({"error": "vlc not found"}, 500)
                return
            subprocess.Popen([vlc, target], close_fds=True)
            self._send({"ok": True, "player": vlc, "kind": kind, "target": target})
        else:
            self._send({"error": "unknown endpoint"}, 404)


if __name__ == "__main__":
    get_client()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"tgview_api listening on 127.0.0.1:{PORT}")
    srv.serve_forever()
