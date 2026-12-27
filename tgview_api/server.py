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
import re
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 看门狗拉起的进程 stdout 是 gbk：频道名带 emoji 会炸 print（_bulk_run 曾因此 FATAL）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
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
# 缓存根目录：env TGVIEW_CACHE 优先（宿主注入），默认写死 D 盘绝对路径。
# 2026-12-27 阿垚决策：不再跟随 HERE 回退——曾经插件/仓库/手动三种拉起方式
# 各自落到不同 cache 目录，queue/scope/镜像看起来全"丢"了。写死默认后
# 无论谁拉起、从哪拉起都读写同一目录；TGVIEW_CACHE 仅作显式覆盖。
DEFAULT_CACHE = r"D:\dsh-tgview-cache"
CACHE = os.path.abspath(os.environ.get("TGVIEW_CACHE") or DEFAULT_CACHE)
CACHE_REAL = os.path.realpath(CACHE)
AVATARS = os.path.join(CACHE, "avatars")
STREAM_DIR = os.path.join(CACHE, "streams")
DOWNLOADS_JSON = os.path.join(CACHE, "downloads.json")
# 被封禁频道名单（JSON 数组）：Telegram 侧封掉的频道只走本地缓存，
# 所有请求路径不碰 get_client（2026-12-26 阿垚决策：E爱熟女乱伦TV 等）
BANNED_JSON = os.path.join(CACHE, "banned.json")
_BANNED_LOCK = threading.Lock()


def _banned():
    try:
        # utf-8-sig：容忍带 BOM 的手工编辑（PowerShell 默认写 BOM）
        with open(BANNED_JSON, encoding="utf-8-sig") as f:
            return frozenset(int(x) for x in json.load(f))
    except Exception:
        return frozenset()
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
    # tmp 名带线程标识：同 cid 并发写各写各的 tmp，不互相截断
    tmp = _mirror_path(cid) + f".tmp.{threading.get_ident()}"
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


_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _mime_from_ext(p):
    """按扩展名推 mime；认不出回 octet-stream（/stream 缓存命中分支用）。"""
    return _MIME_BY_EXT.get(os.path.splitext(p)[1].lower(), "application/octet-stream")


def _remove_partial(p):
    """删 telethon 落盘残件：file=p 时 telethon 实际写 p+自动补的扩展名，
    所以要按 _MEDIA_EXTS 遍历删 p 与各 p+ext 的 size>0 残件。"""
    for ext in _MEDIA_EXTS:
        q = p + ext
        try:
            if os.path.exists(q) and os.path.getsize(q) > 0:
                os.remove(q)
        except OSError:
            pass


def _candidate_paths(p):
    """p 与 p+各扩展名 中实际存在的路径（telethon 可能自动补扩展名）。"""
    out = []
    for ext in _MEDIA_EXTS:
        q = p + ext
        if os.path.exists(q):
            out.append(q)
    return out


def _safe_name(name, fallback):
    """document 文件名消毒：剥目录段/绝对路径，空或 ./.. 回退 fallback。"""
    base = os.path.basename(str(name).replace("\\", "/"))
    base = os.path.normpath(base)
    if not base or base in (".", ".."):
        return fallback
    return base


def _safe_target(out, name, fallback):
    """join(out, name) 后校验 realpath 落在 out 内；逃逸则回退 fallback。"""
    p = os.path.join(out, name)
    out_real = os.path.realpath(out)
    p_real = os.path.realpath(p)
    if p_real != out_real and not p_real.startswith(out_real + os.sep):
        p = os.path.join(out, fallback)
    return p


# 下载写锁：同目标路径的并发写串行化（/avatar、thumb_path 同 key 交错写）
_DL_LOCKS = {}
_DL_LOCKS_GATE = threading.Lock()


def _dl_lock_for(path):
    with _DL_LOCKS_GATE:
        lk = _DL_LOCKS.get(path)
        if lk is None:
            lk = _DL_LOCKS[path] = threading.Lock()
        return lk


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
        # 身份核对：前端能看见"当前服务用的是哪个缓存目录/哪个进程"，
        # 目录分裂事故（2026-12-26/27）后加的体检项
        "cache": CACHE_REAL,
        "pid": os.getpid(),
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
# 定时任务停止信号：_pf_job/_pfjob_videos 在页间检查，见 True 即收尾
_PF_STOP = [False]
_DAY_STOP_PATH = os.path.join(CACHE, "day-manual-stop.json")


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
# /linkpost 内存缓存：url -> (单调时钟, 数据)，10 分钟 TTL，防滚动重渲染重复打 RPC
_LP_MEM = {}


def _scope_load():
    """读 scope.json。兼容两代格式：
    新 {"ids": [...]|None, "ts": float, "titles": {id: title}}；旧 纯数组。
    ids 缺失/None=从没设置过（走默认标题匹配）；[]=明确清空。
    损坏（写一半被杀）当没设置过，不炸。"""
    try:
        with open(SCOPE_JSON, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, list):
            return {"ids": [str(i) for i in d], "ts": 0.0, "titles": {}}
        if isinstance(d, dict) and isinstance(d.get("ids"), list):
            return {"ids": [str(i) for i in d["ids"]],
                    "ts": float(d.get("ts") or 0.0),
                    "titles": {str(k): str(v) for k, v in (d.get("titles") or {}).items()}}
    except Exception:
        pass
    return {"ids": None, "ts": 0.0, "titles": {}}


def _scope_save(ids, titles=None):
    """原子写 scope.json（tmp+replace）；ids 保留 None（没设置过）与 []（明确空）之别。"""
    old = _scope_load()
    doc = {"ids": [str(i) for i in ids] if ids is not None else None,
           "ts": _time.time(),
           "titles": {**(old.get("titles") or {}), **({str(k): str(v) for k, v in (titles or {}).items()})}}
    tmp = SCOPE_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, SCOPE_JSON)
    return doc


def _scope_ids():
    """用户勾选的分组 id 列表；没配置过返回 None（走默认标题匹配）。"""
    ids = _scope_load()["ids"]
    return None if ids is None else list(ids)


def _client_filters(client):
    now = _time.time()
    if _SCOPE_MEM["filters"] is None or now - _SCOPE_MEM["t"] > 60:
        # 先记时间：失败也不每请求重试一遍 RPC（单次往返约 5s，缩略图会全被拖慢）
        _SCOPE_MEM["t"] = now
        try:
            _SCOPE_MEM["filters"] = call(client(GetDialogFiltersRequest()), 30)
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
# TASKS 跨 handler/worker 线程读写：dict 级操作与落盘快照一律持锁
_TASKS_LOCK = threading.RLock()
_TASKS_KEEP = 500


def _save_tasks():
    with _TASKS_LOCK:
        os.makedirs(CACHE, exist_ok=True)
        rows = sorted(TASKS.values(), key=lambda t: t.get("created", 0))
        if len(rows) > _TASKS_KEEP:
            rows = rows[-_TASKS_KEEP:]
        tmp = DOWNLOADS_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.replace(tmp, DOWNLOADS_JSON)


def _load_tasks():
    with _TASKS_LOCK:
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
        except Exception as exc:
            print(f"[tgview] _load_tasks failed: {type(exc).__name__}: {exc}", flush=True)


WORKERS = 5
_PREFETCH = {}
_PQ_LOCK = threading.Lock()
# 每频道在 worker 队列里的未完成任务数：分组串行推进等它清零
_PF_PENDING = {}


def _pf_pending_add(cid, n=1):
    with _PQ_LOCK:
        _PF_PENDING[cid] = _PF_PENDING.get(cid, 0) + n


def _pf_pending_dec(cid, n=1):
    with _PQ_LOCK:
        v = _PF_PENDING.get(cid, 0) - n
        _PF_PENDING[cid] = v if v > 0 else 0


def _pf_pending(cid):
    with _PQ_LOCK:
        return _PF_PENDING.get(cid, 0)
_MIRROR_LOCK = threading.Lock()
_MSG_REFRESHING = set()
_MSG_REFRESH_LOCK = threading.Lock()


def _topic_oldest_first(cid, tv, limit, after):
    """话题最旧优先:GetReplies 只支持向后翻页。
    首开反向遍历全量(封顶 100 页 × 100 条)写镜像并立 full_topics 标记;
    之后各页直接走镜像。增量数据不算全量,无标记时重新遍历。"""
    mir0 = _mirror_load(cid)
    store0 = (mir0.get("msgs") or {}).get(str(tv)) or []
    full_flag = (mir0.get("full_topics") or {}).get(str(tv))
    if full_flag and store0:
        pool = sorted(store0, key=lambda r: r["id"])
        if after:
            pool = [r for r in pool if r["id"] > after]
        return pool[:limit]
    client = get_client()
    all_rows = []
    offset = 0
    for _ in range(100):
        kw2 = {
            "offset_id": offset,
            "offset_date": None,
            "add_offset": 0,
            "max_id": offset if offset else 0,
            "min_id": 0,
            "hash": 0,
            "limit": 100,
        }
        try:
            res = call(
                client(GetRepliesRequest(peer=PeerChannel(cid), msg_id=tv, **kw2)), 60
            )
        except Exception:
            break
        page = list(res.messages or [])
        if not page:
            break
        for m in page:
            all_rows.append(msg_row(m, None))
        offset = min(m.id for m in page)
        if len(page) < 100:
            break
    if all_rows:
        all_rows.sort(key=lambda r: r["id"])
        if _chat_in_scope(client, cid):
            with _MIRROR_LOCK:
                mir2 = _mirror_load(cid)
                st = mir2.setdefault("msgs", {})
                old = {r["id"]: r for r in (st.get(str(tv)) or [])}
                for r in all_rows:
                    old[r["id"]] = r
                st[str(tv)] = [old[k] for k in sorted(old)][-10000:]
                mir2.setdefault("full_topics", {})[str(tv)] = 1
                mir2["msgs"] = st
                _mirror_save(cid, mir2)
    if after:
        all_rows = [r for r in all_rows if r["id"] > after]
    return all_rows[:limit]


# ---------- 批量离线缓存:一组一文件夹 + 标题绑定文件名 + manifest/posts.md ----------
BULK_ROOT = os.path.join(CACHE, "bulk")


def _bulk_sanitize(s, n):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (s or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:n] if s else "") or "untitled"


def _bulk_msg_title(m, fallback):
    t = txt(getattr(m, "text", None)) or ""
    line = t.strip().splitlines()[0] if t.strip() else ""
    return _bulk_sanitize(line or fallback, 80)


def _bulk_existing(base):
    import glob
    return bool(glob.glob(base + ".*"))


async def _bulk_topic_pages(client, cid, tv):
    """GetReplies 反向遍历:逐页 yield 消息(旧→新),直到翻完。"""
    offset = 0
    while True:
        kw = {"offset_id": offset, "offset_date": None, "add_offset": 0,
              "max_id": offset if offset else 0, "min_id": 0, "hash": 0, "limit": 100}
        try:
            res = await client(GetRepliesRequest(peer=PeerChannel(cid), msg_id=tv, **kw))
        except Exception:
            return
        page = list(res.messages or [])
        if not page:
            return
        page.reverse()
        yield page
        if len(page) < 100:
            return
        offset = page[0].id


async def _bulk_chat_pages(client, cid):
    """主消息流正向遍历(min_id 翻页,旧→新)。"""
    after = None
    while True:
        if after:
            msgs = list(await client.get_messages(PeerChannel(cid), min_id=after, limit=100, reverse=True))
        else:
            msgs = list(await client.get_messages(PeerChannel(cid), limit=100, reverse=True))
        if not msgs:
            return
        yield msgs
        if len(msgs) < 100:
            return
        after = msgs[-1].id




def _bulk_folder_stats(title):
    """单频道批量缓存足迹:文件数/字节数/manifest 帖数,无目录回 None"""
    root = os.path.join(BULK_ROOT, _bulk_sanitize(title, 60))
    if not os.path.isdir(root):
        return None
    files = 0
    byts = 0
    mids = set()
    try:
        for dirpath, _dirnames, fnames in os.walk(root):
            for fn in fnames:
                if fn == "posts.md":
                    continue
                p = os.path.join(dirpath, fn)
                if fn == "manifest.json":
                    try:
                        with open(p, encoding="utf-8") as f:
                            for x in json.load(f):
                                if x.get("mid") is not None:
                                    mids.add(int(x["mid"]))
                    except Exception:
                        pass
                    continue
                files += 1
                try:
                    byts += os.path.getsize(p)
                except OSError:
                    pass
    except OSError:
        return None
    return {"files": files, "bytes": byts, "mids": len(mids)}


_MAN_MEM = {}


def _manifest_mids(root):
    """manifest 的 mid 集合,30s 缓存:/cachecheck 判帖子是否已缓存"""
    now = _time.time()
    hit = _MAN_MEM.get(root)
    if hit and now - hit[0] < 30:
        return hit[1]
    mids = set()
    if os.path.isdir(root):
        for dirpath, _dirnames, fnames in os.walk(root):
            if "manifest.json" not in fnames:
                continue
            try:
                with open(os.path.join(dirpath, "manifest.json"), encoding="utf-8") as f:
                    mids |= {int(x.get("mid")) for x in json.load(f) if x.get("mid") is not None}
            except Exception:
                pass
    _MAN_MEM[root] = (now, mids)
    return mids


_BULK_INDEX_MEM = {"t": 0.0, "map": {}}
_TITLE_CID_MEM = {}
_BULK_INDEX_LOCK = threading.Lock()
_BULK_INDEX_STARTED = [False]


def _title_cid_map():
    """bulk 目录名(净化后的频道标题) → cid，从会话镜像反查"""
    title_cid = {}
    try:
        for d in (_mirror_load(0).get("dialogs") or []):
            t = (d.get("title") or "").strip()
            if t and d.get("id"):
                title_cid.setdefault(_bulk_sanitize(t, 60), int(d["id"]))
    except Exception:
        pass
    return title_cid


def _bulk_index_build():
    """后台重建 bulk 索引。请求路径绝不现算：_loop 忙于 AES 解密时，
    请求线程同步 walk+getsize 19k 文件会被饿 10 多秒（实测首条 17s、次条 0.01s）。"""
    out = {}
    title_cid = _title_cid_map()
    global _TITLE_CID_MEM
    _TITLE_CID_MEM = dict(title_cid)
    if os.path.isdir(BULK_ROOT):
        for dirpath, _dirnames, fnames in os.walk(BULK_ROOT):
            # 文件名兜底：不依赖 manifest（2026-12-26 空跑覆写事故）
            rel = os.path.relpath(dirpath, BULK_ROOT)
            chan = rel.split(os.sep)[0] if rel and rel != "." else ""
            cid = title_cid.get(chan)
            if "manifest.json" not in fnames:
                man_entries = []
            else:
                try:
                    with open(os.path.join(dirpath, "manifest.json"), encoding="utf-8") as f:
                        man_entries = json.load(f)
                except Exception:
                    man_entries = []
            for x in man_entries:
                m = re.match(r"t\.me/c/(\d+)/(\d+)$", str(x.get("link") or ""))
                if not m or not x.get("file"):
                    continue
                p = os.path.join(dirpath, x["file"])
                try:
                    if os.path.getsize(p) > 0:
                        out[(int(m.group(1)), int(m.group(2)))] = p
                except OSError:
                    pass
            if cid:
                for fn in fnames:
                    fm = re.match(r"^(\d+)_", fn)
                    if not fm:
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        sz = os.path.getsize(p)
                    except OSError:
                        continue
                    if sz <= 0:
                        continue
                    key = (cid, int(fm.group(1)))
                    old = out.get(key)
                    if old is None or sz > _safe_size(old):
                        out[key] = p
    with _BULK_INDEX_LOCK:
        _BULK_INDEX_MEM["t"] = _time.time()
        _BULK_INDEX_MEM["map"] = out


def _bulk_index_refresh_loop():
    while True:
        try:
            _bulk_index_build()
        except Exception:
            pass
        _time.sleep(60)


def _bulk_index():
    if not _BULK_INDEX_STARTED[0]:
        _BULK_INDEX_STARTED[0] = True
        threading.Thread(target=_bulk_index_refresh_loop, daemon=True).start()
    return _BULK_INDEX_MEM["map"]


def _bulk_lookup(cid, mid):
    return _bulk_index().get((int(cid), int(mid)))


def _safe_size(p):
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


_FFMPEG_BIN = [None]


def _ffmpeg_bin():
    if _FFMPEG_BIN[0] is None:
        import shutil
        _FFMPEG_BIN[0] = shutil.which("ffmpeg") or (
            r"C:\Users\Yaojie\AppData\Local\Microsoft\WinGet\Packages"
            r"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
            r"\ffmpeg-9.1-full_build\bin\ffmpeg.exe"
        )
    return _FFMPEG_BIN[0]


_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _bulk_thumb(cid, mid):
    """bulk 归档媒体当缩略图：图片原片直接给；视频 ffmpeg 抽一帧落 th_ 缓存。
    认不出回 None，调用方再走实时。"""
    bp = _bulk_lookup(cid, mid)
    if not bp:
        return None
    ext = os.path.splitext(bp)[1].lower()
    poster = os.path.join(CACHE, f"th_{cid}_{mid}.jpg")
    if ext in _IMG_EXTS:
        if os.path.exists(poster) and os.path.getsize(poster) > 0:
            return poster
        try:
            import shutil as _sh
            _sh.copyfile(bp, poster)
            return poster
        except OSError:
            return bp
    if ext in _VIDEO_EXTS:
        if os.path.exists(poster) and os.path.getsize(poster) > 0:
            return poster
        ff = _ffmpeg_bin()
        if not ff or not os.path.exists(ff):
            return None
        try:
            r = subprocess.run(
                [ff, "-y", "-ss", "1", "-i", bp, "-frames:v", "1",
                 "-vf", "scale=320:-2", "-q:v", "5", poster],
                timeout=30, capture_output=True)
            if r.returncode == 0 and os.path.exists(poster) and os.path.getsize(poster) > 0:
                return poster
        except Exception:
            pass
    return None


_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".wmv", ".ogv", ".3gp")


# ---------------- 缓存队列（2026-12-26 阿垚决策：进程内调度线程） ----------------
# 状态落盘 queue.json：state=running/paused/stopped 记录意图，
# 意外重启后 running 接着跑、stopped/paused 保持不动；running 中的项回 pending 断点续跑。
QUEUE_JSON = os.path.join(CACHE, "queue.json")
_QUEUE_LOCK = threading.Lock()
_QUEUE_MEM = {"state": "stopped", "items": [], "settings": {"video_min": 600}}
_QUEUE_STOP = [False]     # 停止：掐当前下载并清残件
_QUEUE_PAUSE = [False]    # 暂停：当前项下完再停
_QUEUE_FUT = [None]       # 当前 item 的 future，停止时跨线程 cancel
_VERIFY_REPORT = os.path.join(CACHE, "verify-report.json")
DL_DIR_SAFE = r"C:\Users\Yaojie\Downloads"


def _dl_name_ok(fn):
    """tgview 落盘命名：{cid}_{mid}.* 或 {mid}_{标题}.*；裸数字名不算（误删教训）"""
    return bool(re.match(r"^\d+_\w", fn)) or bool(re.match(r"^\d+_\d+\.", fn))


def _queue_load():
    try:
        with open(QUEUE_JSON, encoding="utf-8-sig") as f:
            d = json.load(f)
        _QUEUE_MEM["state"] = d.get("state") or "stopped"
        _QUEUE_MEM["items"] = d.get("items") or []
        st = d.get("settings") or {}
        if st.get("video_min"):
            _QUEUE_MEM["settings"]["video_min"] = max(0, int(st["video_min"]))
    except Exception:
        _QUEUE_MEM["state"] = "stopped"
        _QUEUE_MEM["items"] = []
    for it in _QUEUE_MEM["items"]:
        if it.get("status") == "running":
            it["status"] = "pending"   # 上次会话跑一半的：回 pending 续跑
        it.setdefault("progress", {})
        it.setdefault("error", "")


def _queue_save():
    try:
        tmp = QUEUE_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_QUEUE_MEM, f, ensure_ascii=False)
        os.replace(tmp, QUEUE_JSON)
    except OSError:
        pass


def _queue_snapshot():
    with _QUEUE_LOCK:
        rep = None
        try:
            with open(_VERIFY_REPORT, encoding="utf-8-sig") as f:
                rep = json.load(f)
        except Exception:
            rep = None
        return {"state": _QUEUE_MEM["state"], "items": _QUEUE_MEM["items"],
                "settings": dict(_QUEUE_MEM["settings"]),
                "cache_gb": _cache_footprint_gb(),
                "log": list(_QLOG[-120:]),
                "last_scan": {k: rep.get(k) for k in ("ts", "scanned", "invalid", "deleted", "bytes_freed")} if rep else None}


def _queue_add(cid, topic, title):
    with _QUEUE_LOCK:
        for it in _QUEUE_MEM["items"]:
            if it["cid"] == int(cid) and it.get("topic") == (int(topic) if topic else None):
                return it
        it = {
            "id": "%s_%s" % (cid, topic if topic else "main"),
            "cid": int(cid), "topic": int(topic) if topic else None,
            "title": title or str(cid), "status": "pending",
            "added_at": _time.time(), "progress": {}, "error": "",
        }
        _QUEUE_MEM["items"].append(it)
        _queue_save()
        return it


def _queue_find(qid):
    with _QUEUE_LOCK:
        return next((it for it in _QUEUE_MEM["items"] if it["id"] == qid), None)


def _queue_set_state(st):
    with _QUEUE_LOCK:
        _QUEUE_MEM["state"] = st
        if st == "running":
            _QUEUE_PAUSE[0] = False
            _QUEUE_STOP[0] = False
        _queue_save()


def _queue_pause():
    with _QUEUE_LOCK:
        _QUEUE_PAUSE[0] = True
        _QUEUE_MEM["state"] = "paused"
        _queue_save()
    _qlog("暂停：当前项下完再停")


def _queue_stop():
    with _QUEUE_LOCK:
        _QUEUE_MEM["state"] = "stopped"
        _QUEUE_PAUSE[0] = False
        _QUEUE_STOP[0] = True
        _queue_save()
    _qlog("停止：掐当前下载")
    fut = _QUEUE_FUT[0]
    if fut is not None:
        try:
            fut.cancel()
        except Exception:
            pass


def _queue_item_action(qid, action):
    with _QUEUE_LOCK:
        it = next((x for x in _QUEUE_MEM["items"] if x["id"] == qid), None)
        if not it:
            return None
        if action == "cancel" and it["status"] in ("pending", "running"):
            it["status"] = "cancelled"
            _QUEUE_STOP[0] = True   # running 项交给调度线程掐
        elif action == "retry" and it["status"] in ("failed", "cancelled", "done", "skipped"):
            # 重试 = 续扫/增量：水位和游标都保留，只补没走完和新消息
            it["status"] = "pending"
            it["error"] = ""
        elif action == "rescan":
            # 重新扫 = 清水位/游标/计数，从头全量来
            prog = it.setdefault("progress", {})
            for k in ("cursors", "heads", "scan_at", "topics_done_ids"):
                prog.pop(k, None)
            for k in ("pages", "msgs_seen", "imgs", "vids", "texts", "errors", "skipped", "hb"):
                prog.pop(k, None)
            it.pop("total_posts", None)
            it["status"] = "pending"
            it["error"] = ""
        elif action == "remove":
            _QUEUE_MEM["items"] = [x for x in _QUEUE_MEM["items"] if x["id"] != qid]
        _queue_save()
        return it


_TEXT_SEEN = {}


def _q_append_text(item, folder, m, txt):
    """纯文本帖落 posts.md：本地写、秒级完成、去重"""
    seen = _TEXT_SEEN.get(item["id"])
    if seen is None:
        seen = set()
        _TEXT_SEEN[item["id"]] = seen
        for dirpath, _dn, fnames in os.walk(folder):
            if "posts.md" in fnames:
                try:
                    with open(os.path.join(dirpath, "posts.md"), encoding="utf-8") as f:
                        seen |= {int(x) for x in re.findall(r"^\[(\d+)\]", f.read(), re.M)}
                except Exception:
                    pass
    if m.id in seen:
        return
    seen.add(m.id)
    os.makedirs(folder, exist_ok=True)
    try:
        dt = m.date.strftime("%Y-%m-%d %H:%M")
    except Exception:
        dt = ""
    with open(os.path.join(folder, "posts.md"), "a", encoding="utf-8") as f:
        f.write("[%d] %s\n%s\n\n" % (m.id, dt, txt.replace("\n", " ")[:500]))
    prog = item.setdefault("progress", {})
    prog["texts"] = prog.get("texts", 0) + 1
    prog["hb"] = _time.time()
    _queue_save()
    _qlog("[%d] %s · 缓存完成（文本）" % (m.id, _bulk_msg_title(m, "媒体帖")[:24]))


_CACHE_FP = [0.0, 0.0]

_QLOG = []


def _qlog(msg):
    _QLOG.append("%s %s" % (_time.strftime("%H:%M:%S"), msg))
    if len(_QLOG) > 300:
        del _QLOG[:-300]


def _cache_footprint_gb():
    """bulk/streams/thumbs/mirror 四个目录总占用，10s 缓存一次防轮询压盘"""
    now = _time.time()
    if now - _CACHE_FP[0] < 10:
        return _CACHE_FP[1]
    total = 0
    for root in (BULK_ROOT,
                 os.path.join(CACHE, "streams"),
                 os.path.join(CACHE, "thumbs"),
                 os.path.join(CACHE, "mirror")):
        for dirpath, _dn, fnames in os.walk(root):
            for fn in fnames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    pass
    _CACHE_FP[0] = now
    _CACHE_FP[1] = round(total / 1073741824.0, 2)
    return _CACHE_FP[1]


def _fmt_sz(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d%s" if u == "B" else "%.1f%s") % (n, u)
        n /= 1024.0


def _queue_video_min():
    with _QUEUE_LOCK:
        return int(_QUEUE_MEM["settings"].get("video_min") or 600)


def _queue_set_video_min(value):
    """全局统一门槛：所有 pending/running 项共用，不再逐条设"""
    with _QUEUE_LOCK:
        _QUEUE_MEM["settings"]["video_min"] = max(0, int(value or 0))
        _queue_save()
        return dict(_QUEUE_MEM["settings"])


def _queue_clear_done():
    with _QUEUE_LOCK:
        _QUEUE_MEM["items"] = [x for x in _QUEUE_MEM["items"]
                               if x["status"] not in ("done", "cancelled")]
        _queue_save()


def _queue_reorder(order):
    with _QUEUE_LOCK:
        by_id = {x["id"]: x for x in _QUEUE_MEM["items"]}
        new = [by_id[i] for i in order if i in by_id]
        new += [x for x in _QUEUE_MEM["items"] if x["id"] not in order]
        _QUEUE_MEM["items"] = new
        _queue_save()


# ---- 完验：ffprobe 快检（moov/流索引读得出来才算能用） ----
_FFPROBE = [None]


def _ffprobe_bin():
    if _FFPROBE[0] is None:
        import shutil as _sh
        _FFPROBE[0] = _sh.which("ffprobe") or (
            r"C:\Users\Yaojie\AppData\Local\Microsoft\WinGet\Packages"
            r"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
            r"\ffmpeg-9.1-full_build\bin\ffprobe.exe"
        )
    return _FFPROBE[0]


def _verify_media(path):
    """返回 (ok, reason)。视频走 ffprobe；图片只查非空。"""
    try:
        sz = os.path.getsize(path)
    except OSError:
        return False, "stat-fail"
    if sz == 0:
        return False, "zero-byte"
    ext = os.path.splitext(path)[1].lower()
    if ext not in _VIDEO_EXTS:
        return True, ""
    ff = _ffprobe_bin()
    if not ff or not os.path.exists(ff):
        return True, ""   # 没探针就别误杀
    try:
        r = subprocess.run([ff, "-v", "error", "-show_entries", "stream=codec_type",
                            "-of", "json", path], capture_output=True, timeout=25)
    except subprocess.TimeoutExpired:
        return False, "probe-timeout"
    except OSError:
        return True, ""
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return False, ("probe-fail: " + (err[-1][:100] if err else "rc=%s" % r.returncode))
    return True, ""


def _queue_scan_videos():
    """存量视频完整性扫描：验不过的删掉（阿垚已授权），报告落 verify-report.json"""
    dirs = [os.path.join(CACHE, "bulk"), os.path.join(CACHE, "streams"), DL_DIR_SAFE]
    skip_dirs = (os.path.join(DL_DIR_SAFE, "speedtest"),)
    invalid, scanned, deleted, freed = [], 0, 0, 0
    for root in dirs:
        if not os.path.isdir(root):
            continue
        for dirpath, _dn, fnames in os.walk(root):
            if root == DL_DIR_SAFE and any(dirpath.startswith(s) for s in skip_dirs):
                continue
            for fn in fnames:
                if os.path.splitext(fn)[1].lower() not in _VIDEO_EXTS:
                    continue
                if root == DL_DIR_SAFE and not _dl_name_ok(fn):
                    continue
                scanned += 1
                p = os.path.join(dirpath, fn)
                ok, reason = _verify_media(p)
                if ok:
                    continue
                sz = 0
                try:
                    sz = os.path.getsize(p)
                except OSError:
                    pass
                invalid.append({"path": p, "size": sz, "reason": reason})
                try:
                    os.remove(p)
                    deleted += 1
                    freed += sz
                except OSError:
                    pass
    rep = {"ts": _time.time(), "scanned": scanned, "invalid": len(invalid),
           "deleted": deleted, "bytes_freed": freed, "detail": invalid[:200]}
    tmp = _VERIFY_REPORT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _VERIFY_REPORT)
    return rep


# ---- 调度线程：串行消费队列，人肉节奏，FloodWait 退让 ----
import random as _qrand
import concurrent.futures as _cf


async def _q_pace(item, lo, hi):
    while _QUEUE_PAUSE[0] or _QUEUE_STOP[0]:
        await asyncio.sleep(0.5)
    await asyncio.sleep(_qrand.uniform(lo, hi))


async def _q_guarded(fn):
    for attempt in (0, 1):
        try:
            # 单调用 90s 封顶：telethon 内部对 429 风暴会无限重连，
            # 不套超时 walker 会假装活着地挂死
            return await asyncio.wait_for(fn(), 90)
        except Exception as exc:
            if type(exc).__name__ == "FloodWaitError":
                wait = int(getattr(exc, "value", 0) or 0)
                # 短退让等一等再试；等太长就抛出去让条目 failed，界面给重试按钮
                if wait and wait <= 120 and attempt == 0:
                    _wlog("[q] flood wait %ss, backoff" % wait)
                    _qlog("flood %ss，退让等待" % wait)
                    await asyncio.sleep(wait + _qrand.randint(1, 3))
                    continue
                _wlog("[q] flood wait %ss too long, fail item" % wait)
                _qlog("flood %ss 太长，本条失败待重试" % wait)
                raise
            raise


async def _q_lane(client, item, folder, queue, is_video):
    vm = _queue_video_min()
    prog = item.setdefault("progress", {})
    while True:
        # 暂停/停止在 get 之前等：get 之后才检查会漏 task_done 挂死 join
        while _QUEUE_PAUSE[0] and not _QUEUE_STOP[0]:
            await asyncio.sleep(0.5)
        m, base = await queue.get()
        if m is None or _QUEUE_STOP[0]:
            queue.task_done()
            return
        try:
            title = _bulk_msg_title(m, "媒体帖")[:24]
            if is_video:
                dur = getattr(getattr(m, "media", None), "video", None)
                dur = getattr(dur, "duration", None) if dur else None
                if dur is None or dur <= vm:
                    prog["skipped"] = prog.get("skipped", 0) + 1
                    _qlog("[%d] %s · 跳过（视频 %ss 低于门槛）" % (m.id, title, dur))
                    continue
                if _bulk_existing(base):
                    prog["skipped"] = prog.get("skipped", 0) + 1
                    _qlog("[%d] %s · 跳过（已缓存）" % (m.id, title))
                    continue
                await _q_pace(item, 3.0, 8.0)
                _qlog("[%d] %s · 开始缓存…" % (m.id, title))
                p = await _q_guarded(lambda: client.download_media(m, file=base))
                sz = os.path.getsize(p) if p and os.path.exists(p) else 0
                ok, reason = _verify_media(p) if p else (False, "no-path")
                if not ok:
                    prog["errors"] = prog.get("errors", 0) + 1
                    _wlog("[q] verify-fail %s: %s" % (p, reason))
                    for q in glob.glob(base + ".*"):
                        try:
                            os.remove(q)
                        except OSError:
                            pass
                else:
                    prog["vids"] = prog.get("vids", 0) + 1
                    prog["posts"] = prog.get("posts", 0) + 1
                    _qlog("[%d] %s · 缓存完成（视频 %s）" % (m.id, title, _fmt_sz(sz)))
                    if sz > 10 * 1024 * 1024:
                        await asyncio.sleep(min(15.0, sz / (10 * 1024 * 1024)))
            else:
                if _bulk_existing(base):
                    _qlog("[%d] %s · 跳过（已缓存）" % (m.id, title))
                    continue
                await _q_pace(item, 0.8, 2.0)
                _qlog("[%d] %s · 开始缓存…" % (m.id, title))
                p = await _q_guarded(lambda: client.download_media(m, file=base))
                if p:
                    prog["imgs"] = prog.get("imgs", 0) + 1
                    prog["posts"] = prog.get("posts", 0) + 1
                    _qlog("[%d] %s · 缓存完成（图 %s）" % (m.id, title, _fmt_sz(os.path.getsize(p))))
        except asyncio.CancelledError:
            # 停止/取消：清残件再往外抛
            for q in glob.glob(base + ".*"):
                try:
                    os.remove(q)
                except OSError:
                    pass
            raise
        except Exception as exc:
            prog["errors"] = prog.get("errors", 0) + 1
            _wlog("[q] lane exc %s: %s: %s" % (m.id, type(exc).__name__, str(exc)[:120]))
            _qlog("[%d] %s · 缓存失败（%s: %s）" % (m.id, title, type(exc).__name__, str(exc)[:80]))
        finally:
            # task_done 统一在这扣：业务分支（跳过/完成/失败）只 continue/raise，别再调
            # （双扣会把 _unfinished_tasks 扣穿 → ValueError → lane 死 → join 永挂）
            prog["hb"] = _time.time()
            queue.task_done()
            _queue_save()


# 增量/续扫的自愈重叠窗口（条）：崩溃或下载失败可能留下"扫过但没落盘"的洞，
# 每次增量/续扫往回多查这么多条，文件存在即跳（_bulk_existing），洞自动补上。
_Q_OVERLAP = 200


async def _q_walk(client, item, folder, pages_fn, scope_key, cursor=None, head=None):
    """逐页遍历一个 scope，分类入队。pages_fn(after) -> (消息列表 旧→新, next_after)。

    游标语义：cursor = 下一页的 offset；ID >= cursor 的消息都已扫过。
      cursor=None, head=None → 全量扫（最新往旧翻到底）
      cursor=N               → 续扫：从 N 往旧接着翻
      head=M                 → 增量：只处理 (M-overlap, 最新]，翻到 overlap 下界即停
    返回本次扫到的最大消息 ID（没扫到消息返回 None）。水位/游标逐页落盘（原子写），
    崩溃或手动停后从游标续，不重头。
    """
    prog = item.setdefault("progress", {})
    cursors = prog.setdefault("cursors", {})
    scan_at = prog.setdefault("scan_at", {})
    after = cursor
    if cursor is not None:
        _qlog("续扫起点 #%s（ID >= 该值的都已扫过，从这儿往旧接着翻）" % cursor)
    max_id = None
    floor = (head - _Q_OVERLAP + 1) if head is not None else None
    img_q = asyncio.Queue()
    vid_q = asyncio.Queue()
    lanes = [
        asyncio.ensure_future(_q_lane(client, item, folder, img_q, False)),
        asyncio.ensure_future(_q_lane(client, item, folder, vid_q, True)),
    ]
    try:
        while not _QUEUE_STOP[0]:
            out = await _q_guarded(lambda: pages_fn(after))
            if not out:
                break
            msgs, next_after = out
            msgs = list(msgs or [])
            prog["pages"] = prog.get("pages", 0) + 1
            prog["msgs_seen"] = prog.get("msgs_seen", 0) + len(msgs)
            prog["hb"] = _time.time()
            if not msgs:
                _queue_save()
                break
            # 页内顺序无关：ID 极值用聚合算（pages_fn 统一旧→新，但不赌死）
            page_min = min(int(m.id) for m in msgs)
            page_max = max(int(m.id) for m in msgs)
            if max_id is None or page_max > max_id:
                max_id = page_max
            if after is None and head is None and scope_key not in scan_at:
                # 全量扫起步：记下"扫的时候最新到哪"（= 本页最大 ID），续扫时补它之后的新增用
                scan_at[scope_key] = page_max
            _qlog("扫描 第%d页 · %d 条 · 累计 %d 条" % (prog["pages"], len(msgs), prog["msgs_seen"]))
            for m in msgs:
                if floor is not None and m.id < floor:
                    continue  # 增量窗口外：水位已覆盖且不在重叠区，跳过
                md = getattr(m, "media", None)
                if md is None:
                    txt = (getattr(m, "message", "") or "").strip()
                    if txt:
                        _q_append_text(item, folder, m, txt)
                    continue
                kind = type(md).__name__
                base = os.path.join(folder, "%s_%s" % (m.id, _bulk_msg_title(m, "主消息流")))
                if kind == "MessageMediaPhoto":
                    img_q.put_nowait((m, base))
                elif kind == "MessageMediaVideo":
                    vid_q.put_nowait((m, base))
            # 游标落盘（仅全量/续扫趟）：下一页从 page_min 往旧接（ID < page_min，零重复）。
            # 增量趟（floor 给定）不写游标——别覆盖全量扫留下的续扫点。
            if next_after is not None and floor is None:
                cursors[scope_key] = next_after
            _queue_save()  # 每页都存：hb/计数要活着，崩溃续扫才有的凭据
            if floor is not None and page_min < floor:
                break  # 翻过重叠区下界，增量完成
            after = next_after
            if next_after is None or len(msgs) < 100:
                if floor is None:
                    # 全量走完：这个 scope 的总帖数已知
                    item["total_posts"] = (item.get("total_posts") or 0) + prog.get("msgs_seen", 0)
                    _qlog("走完全量：%s 共 %s 条" % (item.get("title"), item.get("total_posts")))
                    cursors.pop(scope_key, None)  # 没有可续的游标了
                break
            await _q_pace(item, 2.0, 5.0)
    finally:
        # 哨兵放队让 lane 退出：否则 lane  drains 完堵在 get()，join 永挂
        img_q.put_nowait((None, None))
        vid_q.put_nowait((None, None))
        try:
            await img_q.join()
            await vid_q.join()
        except asyncio.CancelledError:
            # walk 被取消（手动停止）：join 等不到头。不能就这么走——
            # 不掐 lane 的话僵尸 lane 会接着啃旧队列，跟下一轮的 lane 撞车重复下载
            pass
        for lk in lanes:
            lk.cancel()
        await asyncio.gather(*lanes, return_exceptions=True)
    return max_id


async def _q_latest_id(client, cid, topic=None):
    """频道（或分组）当前最新消息 ID：1 次 RPC。拿不到返回 None。"""
    from telethon.tl.types import PeerChannel
    from telethon.tl.functions.messages import GetRepliesRequest
    peer = PeerChannel(cid)
    try:
        if topic:
            res = await client(GetRepliesRequest(
                peer=peer, msg_id=topic, offset_id=0, offset_date=None,
                add_offset=0, max_id=0, min_id=0, hash=0, limit=1))
            ms = list(getattr(res, "messages", None) or [])
        else:
            ms = list(await client.get_messages(peer, limit=1) or [])
        if not ms:
            return None
        # GetReplies 默认最新在前；get_messages 升序——两种都按最大 ID 算
        return max(int(m.id) for m in ms)
    except Exception:
        return None


async def _q_walk_scope(client, item, folder, pages_fn, scope_key):
    """一个 scope 的完整执行策略：增量 / 续扫 / 全量。返回 True=被停止打断（还有没走完的）。"""
    prog = item.setdefault("progress", {})
    cursors = prog.setdefault("cursors", {})
    heads = prog.setdefault("heads", {})
    scan_at = prog.setdefault("scan_at", {})
    cid = int(item["cid"])
    cursor = cursors.get(scope_key)
    head = heads.get(scope_key)
    if head is not None:
        # 增量：先 1 次 RPC 看有没有新消息，没有就直接完事（阿垚要的"最后一条已缓存就跳"）
        latest = await _q_latest_id(client, cid, item.get("topic") if scope_key != "main" else None)
        if latest is not None and latest <= head:
            _qlog("增量检查：%s 最新 #%s <= 水位 #%s，没有新消息，跳过" % (item.get("title"), latest, head))
            return False
        m = await _q_walk(client, item, folder, pages_fn, scope_key, cursor=None, head=head)
        heads[scope_key] = max(m, head) if m else head
        return bool(_QUEUE_STOP[0])
    if cursor is not None:
        # 续扫：先补 scan_at 之后的新增（如果记过），再从游标往旧接着翻
        sa = scan_at.get(scope_key)
        m1 = None
        if sa is not None:
            latest = await _q_latest_id(client, cid, item.get("topic") if scope_key != "main" else None)
            if latest is not None and latest > sa:
                m1 = await _q_walk(client, item, folder, pages_fn, scope_key, cursor=None, head=sa)
                if m1 and not _QUEUE_STOP[0]:
                    # 补完这段新增：scan_at 推到这，下次续扫不用再重补。
                    # 游标不动：pass A 不写游标，全量扫留下的续扫点才是对的接续位置
                    scan_at[scope_key] = m1
                    _queue_save()
        m2 = await _q_walk(client, item, folder, pages_fn, scope_key, cursor=cursor, head=None)
        # _q_walk 全量走完会自己清游标；被停打断则游标保留，下次接着来
        best = max(x for x in (m1, m2) if x) if (m1 or m2) else None
        if best and not _QUEUE_STOP[0]:
            heads[scope_key] = best
        return bool(_QUEUE_STOP[0])
    # 全量（首次）：_q_walk 第一页会自己记 scan_at
    m = await _q_walk(client, item, folder, pages_fn, scope_key, cursor=None, head=None)
    if m:
        heads[scope_key] = m
    return bool(_QUEUE_STOP[0])


async def _queue_run_item(item):
    cid, topic = int(item["cid"]), item.get("topic")
    client = get_client()
    from telethon.tl.types import PeerChannel
    from telethon.tl.functions.messages import GetForumTopicsRequest, GetRepliesRequest
    prog = item.setdefault("progress", {})
    title = item.get("title") or str(cid)
    root = os.path.join(BULK_ROOT, _bulk_sanitize(title, 60))
    os.makedirs(root, exist_ok=True)
    _img, _vid, _txt = set(), set(), set()
    for dirpath, _dn, fnames in os.walk(root):
        for fn in fnames:
            m = re.match(r"^(\d+)_", fn)
            if not m:
                continue
            (_vid if os.path.splitext(fn)[1].lower() in _VIDEO_EXTS else _img).add(m.group(1))
        if "posts.md" in fnames:
            try:
                with open(os.path.join(dirpath, "posts.md"), encoding="utf-8") as f:
                    _txt |= {int(x) for x in re.findall(r"^\[(\d+)\]", f.read(), re.M)}
            except Exception:
                pass
    item["base_imgs"] = len(_img)
    item["base_vids"] = len(_vid)
    item["base_texts"] = len(_txt)
    item["base_cached"] = len(_img | _vid | _txt)
    # 本轮计数归零重来；游标/水位（cursors/heads/scan_at）是跨轮资产，保留。
    # 2026-12-27 阿垚决策：不再整个 wipe progress——那等于每次都从第一页重扫。
    for k in ("pages", "msgs_seen", "imgs", "vids", "texts", "errors", "skipped", "hb"):
        prog.pop(k, None)
    peer = PeerChannel(cid)

    async def _main_pages(after):
        # 倒序缓存：最新一页起步，offset_id 往旧翻。
        # get_messages 返回降序（新→旧）；统一 reverse 成旧→新，和分组翻页一致：
        # 下一页 offset 取本页最旧那条（ID 严格小于它），零重复往前翻。
        # 2026-12-27 修复：原来直接用 msgs[0].id（降序=本页最大）当 offset，
        # 每页 99 条重复只有 1 条新——264 页才推进 264 条唯一消息。
        if after:
            msgs = await client.get_messages(peer, offset_id=after, limit=100)
        else:
            msgs = await client.get_messages(peer, limit=100)
        msgs = list(msgs or [])
        msgs.reverse()
        if not msgs:
            return msgs, None
        return msgs, (msgs[0].id if len(msgs) == 100 else None)

    if topic:
        label = "topic%d" % topic
        async def _topic_pages(after):
            if after:
                res = await client(GetRepliesRequest(
                    peer=peer, msg_id=topic, offset_id=after, offset_date=None,
                    add_offset=0, max_id=after, min_id=0, hash=0, limit=100))
            else:
                res = await client(GetRepliesRequest(
                    peer=peer, msg_id=topic, offset_id=0, offset_date=None,
                    add_offset=0, max_id=0, min_id=0, hash=0, limit=100))
            msgs = list(res.messages or [])
            msgs.reverse()
            # 分组往旧翻：下一页 offset 取本页最旧那条
            return msgs, (msgs[0].id if len(msgs) == 100 else None)
        try:
            res = await client(GetRepliesRequest(
                peer=peer, msg_id=topic, offset_id=0, offset_date=None,
                add_offset=0, max_id=0, min_id=0, hash=0, limit=1))
            c = int(getattr(res, "count", 0) or 0)
            if c > 1:
                item["total_posts"] = c
        except Exception:
            pass
        await _q_walk_scope(client, item, os.path.join(root, label), _topic_pages, label)
    else:
        stopped = await _q_walk_scope(client, item, os.path.join(root, "00_主消息流"), _main_pages, "main")
        if stopped:
            return
        try:
            ft = await _q_guarded(lambda: client(GetForumTopicsRequest(
                peer=peer, offset_date=None, offset_id=0, offset_topic=0, limit=100)))
            topics = [t for t in (getattr(ft, "topics", None) or []) if not getattr(t, "hidden", False)]
        except Exception:
            topics = []
        done_ids = set(prog.setdefault("topics_done_ids", []))
        for t in topics:
            if _QUEUE_STOP[0]:
                break
            if t.id in done_ids:
                continue  # 这个分组上次已走完（增量/续扫各自判断）
            label = "topic%d" % t.id
            tid = t.id

            async def _tp(after, _tid=tid):
                if after:
                    res = await client(GetRepliesRequest(
                        peer=peer, msg_id=_tid, offset_id=after, offset_date=None,
                        add_offset=0, max_id=after, min_id=0, hash=0, limit=100))
                else:
                    res = await client(GetRepliesRequest(
                        peer=peer, msg_id=_tid, offset_id=0, offset_date=None,
                        add_offset=0, max_id=0, min_id=0, hash=0, limit=100))
                msgs = list(res.messages or [])
                msgs.reverse()
                return msgs, (msgs[0].id if len(msgs) == 100 else None)

            stopped = await _q_walk_scope(client, item, os.path.join(root, label), _tp, label)
            if stopped:
                break
            prog.setdefault("topics_done_ids", []).append(t.id)
            _queue_save()


def _queue_scheduler_loop():
    while True:
        _time.sleep(2)
        try:
            with _QUEUE_LOCK:
                if _QUEUE_MEM["state"] != "running":
                    continue
                item = next((x for x in _QUEUE_MEM["items"] if x["status"] == "pending"), None)
                if item is None:
                    continue
                # 封禁频道直接跳过（banned.json 本地读，不发 RPC）：
                # 封了的频道翻不动历史也下不了媒体，别浪费队列位
                if int(item["cid"]) in _banned():
                    item["status"] = "skipped"
                    item["error"] = "频道封禁，跳过（解除封禁后点重试可恢复）"
                    item["finished_at"] = _time.time()
                    _queue_save()
                    _qlog("[%s] 封禁跳过" % item.get("title"))
                    continue
                item["status"] = "running"
                item["started_at"] = _time.time()
                item["error"] = ""
                _QUEUE_STOP[0] = False
                _queue_save()
                _qlog("[%s] 开始 · %s" % (item.get("title"), "分组#" + str(item.get("topic")) if item.get("topic") else "主消息流+全部"))
            fut = asyncio.run_coroutine_threadsafe(_queue_run_item(item), _loop)
            _QUEUE_FUT[0] = fut
            try:
                fut.result()
                with _QUEUE_LOCK:
                    if item["status"] == "running":
                        item["status"] = "done"
                        item["finished_at"] = _time.time()
                _qlog("[%s] 缓存完成" % item.get("title"))
            except (asyncio.CancelledError, _cf.CancelledError):
                # fut.cancel() 抛的是 concurrent.futures.CancelledError，两个都接
                with _QUEUE_LOCK:
                    item["status"] = "pending"
                    item["error"] = "手动停止，待重试"
                    _QUEUE_STOP[0] = False
            except Exception as exc:
                with _QUEUE_LOCK:
                    if item["status"] == "running":
                        item["status"] = "failed"
                        item["error"] = ("%s: %s" % (type(exc).__name__, exc))[:200]
                        item["finished_at"] = _time.time()
                    _QUEUE_STOP[0] = False
                _qlog("[%s] 失败：%s" % (item.get("title"), ("%s: %s" % (type(exc).__name__, exc))[:120]))
            finally:
                _QUEUE_FUT[0] = None
                _queue_save()
        except Exception:
            pass


def _cached_videos(limit=2000):
    """已落盘视频清单：bulk 索引 + CACHE 根（预抓）+ 流缓存，去重按 (chat, mid)，
    优先 bulk，其次 cache，最后 stream；按修改时间新→旧。"""
    found = {}

    def _add(cid, mid, path, source):
        try:
            st = os.stat(path)
        except OSError:
            return
        if st.st_size <= 0:
            return
        key = (int(cid), int(mid))
        if key not in found:
            found[key] = {
                "chat": int(cid), "mid": int(mid), "path": path,
                "name": os.path.basename(path), "size": st.st_size,
                "mtime": st.st_mtime, "source": source,
            }

    for (cid, mid), p in _bulk_index().items():
        if os.path.splitext(p)[1].lower() in _VIDEO_EXTS:
            _add(cid, mid, p, "bulk")
    try:
        for fn in os.listdir(CACHE):
            m = re.match(r"^(\d+)_(\d+)(\.[a-z0-9]+)?$", fn, re.IGNORECASE)
            if not m or os.path.splitext(fn)[1].lower() not in _VIDEO_EXTS:
                continue
            _add(m.group(1), m.group(2), os.path.join(CACHE, fn), "cache")
    except OSError:
        pass
    try:
        for fn in os.listdir(STREAM_DIR):
            m = re.match(r"^(\d+)_(\d+)\.mp4$", fn)
            if m:
                _add(m.group(1), m.group(2), os.path.join(STREAM_DIR, fn), "stream")
    except OSError:
        pass
    return sorted(found.values(), key=lambda r: -r["mtime"])[:limit]


VIP_CHAT_IDS = [4471743887, 4412976401, 3713226873, 3735708654, 3923012985,
                4297673636, 3729316493, 3567550088, 4384116017, 4249989091]
_VIP_CHAIN_RUNNING = [False]


def _vip_prefetch_chain():
    """VIP 顺序预抓：一次只跑一个频道（_pf_job + _pfjob_videos），
    上一个两边都非 running 再起下一个；5 个 worker 内部并行、熔断/看门狗已在。"""
    if _VIP_CHAIN_RUNNING[0]:
        return
    _VIP_CHAIN_RUNNING[0] = True

    def _run():
        try:
            for cid in VIP_CHAT_IDS:
                try:
                    _maybe_prefetch(get_client(), cid, force=True)
                except Exception:
                    pass
                _maybe_pfvid(cid)
                while True:
                    with _PQ_LOCK:
                        done = (
                            (_PREFETCH.get(cid) or {}).get("state") != "running"
                            and (_PFV.get(cid) or {}).get("state") != "running"
                        )
                    if done:
                        break
                    _time.sleep(5)
                print(f"[vip] prefetch done chat={cid}", flush=True)
        finally:
            _VIP_CHAIN_RUNNING[0] = False

    threading.Thread(target=_run, daemon=True).start()


_GROUP_PRIORITY = ["VIP", "乱乱", "大大"]
_GROUP_DRIVE_RUNNING = [False]


def _group_prefetch_driver(ordered_cids):
    """分组串行推进：同一时刻最多 2 个频道在跑（翻页 job + worker 队列清零），
    跑完一个补下一个；分组顺序由 ordered_cids 给定（VIP→乱乱→大大）。"""
    if _GROUP_DRIVE_RUNNING[0]:
        return
    _GROUP_DRIVE_RUNNING[0] = True

    def _run():
        try:
            client = get_client()
            i = 0
            inflight = []
            while i < len(ordered_cids):
                if _PF_STOP[0]:
                    break
                while len(inflight) >= 2 and not _PF_STOP[0]:
                    inflight = [c for c in inflight if _pf_pending(c) > 0 or
                                (_PREFETCH.get(c) or {}).get("state") == "running" or
                                (_PFV.get(c) or {}).get("state") == "running"]
                    if len(inflight) < 2:
                        break
                    _time.sleep(5)
                cid = ordered_cids[i]
                i += 1
                if cid in inflight:
                    continue
                inflight.append(cid)
                try:
                    _maybe_prefetch(client, cid, force=True)
                except Exception:
                    pass
                _maybe_pfvid(cid)
                print("[group] start chat=%s inflight=%s" % (cid, inflight), flush=True)
            print("[group] driver finished ordered=%d" % len(ordered_cids), flush=True)
        except Exception:
            import traceback
            print("[group] driver error\n%s" % traceback.format_exc(), flush=True)
        finally:
            _GROUP_DRIVE_RUNNING[0] = False

    threading.Thread(target=_run, daemon=True).start()


def _start_group_prefetch(titles):
    """按分组优先级串行启动。titles 里出现几个分组就排几个，
    顺序固定 VIP → 乱乱 → 大大；去重靠 _media_existing 与 running 判断。"""
    _PF_STOP[0] = False
    client = get_client()
    filters = _client_filters(client) or []
    by_title = {}
    for f in (getattr(filters, "filters", None) or []):
        t = txt(getattr(f, "title", None))
        if t in (titles or []):
            by_title[t] = [int(x) for x in (peer_ids(getattr(f, "include_peers", None)) or [])]
    ordered = []
    for t in _GROUP_PRIORITY:
        if t in by_title:
            ordered.extend(by_title[t])
    for t in (titles or []):
        if t not in _GROUP_PRIORITY:
            ordered.extend(by_title.get(t, []))
    _group_prefetch_driver(ordered)
    return ordered


def _cache_sched_loop():
    """到点自动启停：工作日 9-19 白天档、每天 23-5 夜间档。
    白天档尊重手动停标记（day-stop 写过就不自动起）。"""
    mode = None
    _time.sleep(30)  # 等模块加载完：首圈在 import 期跑会撞上 get_client 未定义
    while True:
        try:
            lt = _time.localtime()
            wd, hr = lt.tm_wday, lt.tm_hour
            new = None
            if wd < 5 and 9 <= hr < 19:
                new = "day"
            elif hr >= 23 or hr < 5:
                new = "night"
            if new != mode:
                old = mode
                mode = new
                if old in ("day", "night") and old != new:
                    _PF_STOP[0] = True
                    print("[sched] stop mode=%s" % old, flush=True)
                if new == "day" and not os.path.exists(_DAY_STOP_PATH):
                    _start_group_prefetch(["大大", "VIP", "乱乱"])
                    print("[sched] day start", flush=True)
                if new == "night":
                    _start_group_prefetch(["大大", "VIP", "乱乱"])
                    print("[sched] night start", flush=True)
        except Exception as exc:
            import traceback
            print("[sched] tick error %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()), flush=True)
        _time.sleep(20)


# 到点自动启停已停用（2026-12-26 阿垚决策）：缓存改为手动浏览时落盘
# threading.Thread(target=_cache_sched_loop, daemon=True).start()


# ---- 预抓状态持久化（prefetch-state.json）+ 按频道停 ----
# 2026-12-27 阿垚决策：和缓存队列同一套水位语义——
#   head    = 完整处理过的最新消息 ID（增量起点）
#   cursor  = 全量扫中断后的续扫点（ID >= cursor 都已扫过）
#   scan_at = 全量扫起步时的最新消息 ID（续扫时补它之后的新增）
# 视频预抓用 vid_ 前缀字段共存一份记录。DSH 重启后面板回读真实状态，不再显示 none。
PF_STATE_JSON = os.path.join(CACHE, "prefetch-state.json")
_PF_STATE_LOCK = threading.Lock()
_PF_STATE_MEM = {}
_PF_STOP_CH = set()  # 按频道停：只停这个频道的 job，别家照跑


def _pf_load_state():
    """启动读 prefetch-state.json；坏文件当空。上次没跑完的 running 标成 stopped（可续）。"""
    global _PF_STATE_MEM
    try:
        with open(PF_STATE_JSON, encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict):
            recs = {str(k): dict(v) for k, v in d.items() if isinstance(v, dict)}
            for rec in recs.values():
                if rec.get("state") == "running":
                    rec["state"] = "stopped"  # 进程没了就是中断，不是还在跑
                if rec.get("vid_state") == "running":
                    rec["vid_state"] = "stopped"
            _PF_STATE_MEM = recs
    except Exception:
        pass


def _pf_rec(cid):
    with _PF_STATE_LOCK:
        rec = _PF_STATE_MEM.get(str(cid))
        return dict(rec) if rec else {}


def _pf_persist(cid, **kw):
    """原子合并写该频道的预抓记录（tmp+replace）。"""
    with _PF_STATE_LOCK:
        rec = _PF_STATE_MEM.setdefault(str(cid), {})
        rec.update(kw)
        rec["ts"] = _time.time()
        tmp = PF_STATE_JSON + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_PF_STATE_MEM, f, ensure_ascii=False)
            os.replace(tmp, PF_STATE_JSON)
        except OSError:
            pass


def _pf_stop(cid):
    """全局停 或 这个频道被单独停。"""
    return bool(_PF_STOP[0]) or cid in _PF_STOP_CH


def _pf_latest_id(cid, cl):
    """频道当前最新消息 ID：1 次 RPC；拿不到返回 None。"""
    try:
        ms = list(call(cl.get_messages(PeerChannel(cid), limit=1), 60) or [])
        return max((int(m.id) for m in ms), default=None)
    except Exception:
        return None


def _pf_state(cid):
    """面板可见状态：running 给实时；否则回落持久化记录（重启后也看得见）。"""
    with _PQ_LOCK:
        st = _PREFETCH.get(cid)
        if st:
            return dict(st)
    rec = _pf_rec(cid)
    if rec:
        out = {"state": rec.get("state") or "none",
               "msgs": rec.get("msgs") or 0, "imgs": rec.get("imgs") or 0,
               "imgsDone": rec.get("imgsDone") or 0,
               "head": rec.get("head"), "cursor": rec.get("cursor"), "persisted": True}
        if rec.get("doneTs"):
            out["doneTs"] = rec["doneTs"]
        return out
    return None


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
    # 检查+登记原子做（持 _PQ_LOCK）：同 cid 并发触发只起一个 job
    with _PQ_LOCK:
        st = _PREFETCH.get(cid)
        if st and st.get("state") == "running":
            return
        if not force:
            mir = _mirror_load(cid)
            last = float(mir.get("_pf_ts") or 0)
            if _time.time() - last < 6 * 3600:
                return
        _PREFETCH[cid] = {
            "state": "running", "msgs": 0, "imgs": 0, "imgsDone": 0,
            "started": _time.time(),
        }
    threading.Thread(target=_pf_job, args=(cid,), daemon=True).start()


def _maybe_pfvid(cid):
    """视频预抓入口：running 中就不重复起 job（原子检查+登记）。"""
    with _PQ_LOCK:
        st = _PFV.get(cid)
        if st and st.get("state") == "running":
            return False
        _PFV[cid] = {
            "state": "running", "msgs": 0, "vids": 0, "vidsDone": 0,
            "started": _time.time(),
        }
    threading.Thread(target=_pfjob_videos, args=(cid,), daemon=True).start()
    return True


def _pf_walk(cid, cl, kind, before, floor, record_scan_at=False, acc=None, upd=_pf_update, pfx=""):
    """一趟预抓翻页（kind=img/vid）：从 before（None=最新页）往旧翻，
    翻到 floor（含）或翻完为止；写镜像、缺的媒体入并行队列。

    水位落盘规则：全量/续扫趟（floor=None）逐页推进 cursor（续扫点）；
    增量趟（floor 给定）不动 cursor——中断了下趟从头增量，重叠窗口兜底。
    acc={"msgs":.., "media":..} 跨趟累计计数；upd=运行时状态更新函数；pfx=持久化字段前缀。
    返回 (max_id, stopped)。"""
    acc = acc if acc is not None else {"msgs": 0, "media": 0}
    total_msgs = 0
    max_id = None
    before_out = before
    if before is not None:
        print("[pf] chat=%s kind=%s 续扫起点 #%s（往旧接着翻，不重头）" % (cid, kind, before), flush=True)
    media_key = "imgs" if kind == "img" else "vids"
    while total_msgs < 3000 and not _pf_stop(cid):
        kw = {"limit": 100}
        if before_out:
            kw["offset_id"] = before_out
            kw["max_id"] = before_out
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
        page_min = min(int(m.id) for m in msgs)
        page_max = max(int(m.id) for m in msgs)
        if max_id is None:
            max_id = page_max
            if record_scan_at and before is None:
                # 全量扫起步：记下当时最新，续扫时用它补新增
                _pf_persist(cid, **{pfx + "scan_at": page_max})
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
        total_msgs += len(rows)
        acc["msgs"] += len(rows)
        page = []
        for m in msgs:
            if floor is not None and m.id < floor:
                continue  # 增量窗口外：已缓存且不在重叠区
            media = getattr(m, "media", None)
            mk = type(media).__name__ if media is not None else ""
            if kind == "img":
                hit = mk == "MessageMediaPhoto"
            else:
                hit = mk == "MessageMediaVideo" or (
                    mk == "MessageMediaDocument"
                    and (getattr(media.document, "mime_type", "") or "").startswith("video/"))
            if hit and not _media_existing(cid, m.id):
                page.append(m.id)
        acc["media"] += len(page)
        upd(cid, msgs=acc["msgs"], **{media_key: acc["media"]})
        for mid in page:
            _q.put({"kind": "pfimg" if kind == "img" else "pfvid", "chat": cid, "mid": mid})
            _pf_pending_add(cid)
        before_out = page_min
        if floor is None:
            _pf_persist(cid, **{pfx + "cursor": before_out, pfx + "msgs": acc["msgs"],
                                (pfx + "state") if pfx else "state": "running"})
        else:
            _pf_persist(cid, **{(pfx + "state") if pfx else "state": "running",
                                (pfx + "msgs") if pfx else "msgs": acc["msgs"]})
        if floor is not None and page_min < floor:
            break  # 增量翻过重叠区下界，完事
        if len(msgs) < 100:
            break
    return max_id, _pf_stop(cid)


def _pf_run(cid, kind, upd, pfx, media_key, sem_release=True):
    """图片/视频预抓的统一编排：增量 / 续扫（补新增+接着翻）/ 全量。"""
    cl = get_client()
    rec = _pf_rec(cid)
    cursor = rec.get(pfx + "cursor")
    head = rec.get(pfx + "head")
    scan_at = rec.get(pfx + "scan_at")
    acc = {"msgs": 0, "media": 0}
    stopped = False
    new_head = head
    if head is not None:
        # 增量：1 次 RPC 看有没有新消息，没有就直接完事
        latest = _pf_latest_id(cid, cl)
        if latest is not None and latest <= head:
            upd(cid, state="done", doneTs=_time.time())
            _pf_persist(cid, **{(pfx + "state") if pfx else "state": "done",
                                (pfx + "doneTs") if pfx else "doneTs": _time.time()})
            return
        max_id, stopped = _pf_walk(cid, cl, kind, None, head - _Q_OVERLAP + 1, acc=acc, upd=upd, pfx=pfx)
        if max_id:
            new_head = max(max_id, head)
    elif cursor is not None:
        # 续扫：先补 scan_at 之后的新增（如果记过），再从游标往旧接着翻
        max_id = None
        if scan_at is not None:
            latest = _pf_latest_id(cid, cl)
            if latest is not None and latest > scan_at:
                max_id, stopped = _pf_walk(cid, cl, kind, None, scan_at - _Q_OVERLAP + 1, acc=acc, upd=upd, pfx=pfx)
                if stopped:
                    upd(cid, state="stopped")
                    _pf_persist(cid, **{(pfx + "state") if pfx else "state": "stopped"})
                    return
                if max_id:
                    # 补完这段新增：scan_at 推到这，下次续扫不用再重补
                    _pf_persist(cid, **{pfx + "scan_at": max_id})
        m2, stopped = _pf_walk(cid, cl, kind, cursor, None, acc=acc, upd=upd, pfx=pfx)
        best = max(x for x in (max_id, m2) if x) if (max_id or m2) else None
        if best:
            new_head = best
    else:
        # 全量（首次）
        max_id, stopped = _pf_walk(cid, cl, kind, None, None, record_scan_at=True, acc=acc, upd=upd, pfx=pfx)
        if max_id:
            new_head = max_id
    if stopped:
        upd(cid, state="stopped")
        _pf_persist(cid, **{(pfx + "state") if pfx else "state": "stopped",
                            (pfx + "msgs") if pfx else "msgs": acc["msgs"]})
    else:
        done_ts = _time.time()
        upd(cid, state="done", doneTs=done_ts, **{media_key: acc["media"]})
        _pf_persist(cid, **{(pfx + "state") if pfx else "state": "done",
                            (pfx + "head") if pfx else "head": new_head,
                            (pfx + "cursor") if pfx else "cursor": None,
                            (pfx + "scan_at") if pfx else "scan_at": None,
                            (pfx + "msgs") if pfx else "msgs": acc["msgs"],
                            (pfx + "doneTs") if pfx else "doneTs": done_ts})


def _pf_job(cid):
    """逐页翻全量消息写镜像；图片消息入并行队列落缓存。水位/游标见 _pf_run。"""
    _PF_SEM.acquire()
    try:
        _pf_run(cid, "img", _pf_update, "", "imgs")
    except Exception as exc:
        _pf_update(cid, state="error", message=f"{type(exc).__name__}: {exc}"[:200])
        _pf_persist(cid, state="error", message=("%s: %s" % (type(exc).__name__, exc))[:200])
    finally:
        _PF_STOP_CH.discard(cid)
        _PF_SEM.release()


_PFV = {}


def _pfv_state(cid):
    """面板可见状态：running 给实时；否则回落持久化记录（vid_ 前缀字段）。"""
    with _PQ_LOCK:
        st = _PFV.get(cid)
        if st:
            return dict(st)
    rec = _pf_rec(cid)
    if rec.get("vid_state"):
        return {"state": rec["vid_state"], "msgs": rec.get("vid_msgs") or 0,
                "vids": rec.get("vids") or 0, "vidsDone": rec.get("vidsDone") or 0,
                "head": rec.get("vid_head"), "cursor": rec.get("vid_cursor"), "persisted": True}
    return None


def _pfv_update(cid, **kw):
    with _PQ_LOCK:
        st = _PFV.setdefault(
            cid, {"state": "running", "msgs": 0, "vids": 0, "vidsDone": 0, "started": _time.time()}
        )
        st.update(kw)
        return dict(st)


def _pfjob_videos(cid):
    """整群视频预抓：翻全量消息，视频消息入并行队列落缓存。水位/游标见 _pf_run。"""
    _PF_SEM.acquire()
    try:
        _pf_run(cid, "vid", _pfv_update, "vid_", "vids")
    except Exception as exc:
        _pfv_update(cid, state="error", message=f"{type(exc).__name__}: {exc}"[:200])
        _pf_persist(cid, vid_state="error", message=("%s: %s" % (type(exc).__name__, exc))[:200])
    finally:
        _PF_STOP_CH.discard(cid)
        _PF_SEM.release()


_WLOG = os.path.join(CACHE, "worker-log.txt")
_WLOG_MAX = 2 * 1024 * 1024
# 被看门狗踢掉的 mid：{tries, kind}；tries<3 自愈线程会重新排队，3 次封顶不再试
_SKIP = {}
# 视频熔断：节点掐大传输时连卡 3 次就暂停视频队列 10 分钟，别空转烧队列
_VPAUSE = {"until": 0.0, "fails": 0}


def _wlog(msg):
    try:
        # 超过 ~2MB 截断保留尾部（对齐到行边界），防只追加无限涨
        try:
            if os.path.getsize(_WLOG) > _WLOG_MAX:
                with open(_WLOG, "r", encoding="utf-8", errors="replace") as f:
                    data = f.read()
                keep = data[-(_WLOG_MAX // 2):]
                nl = keep.find("\n")
                if nl >= 0:
                    keep = keep[nl + 1:]
                with open(_WLOG, "w", encoding="utf-8") as f:
                    f.write("[... truncated ...]\n" + keep)
        except OSError:
            pass
        with open(_WLOG, "a", encoding="utf-8") as f:
            f.write(_time.strftime("%H:%M:%S ") + f"w{threading.get_ident() % 1000} " + msg + "\n")
    except OSError:
        pass


async def _download_parallel(client, msg, target, progress_callback=None, parts=4):
    """Document 并行分片下载：N 路 _iter_download 按 stride 取分片，
    偏移写同一预分配文件。非 Document / 小文件回退 download_media。"""
    from telethon import helpers, types as _types
    from telethon.tl.types import InputDocumentFileLocation

    media = getattr(msg, "media", None)
    if not isinstance(media, _types.MessageMediaDocument) or not media.document:
        return await client.download_media(msg, file=target, progress_callback=progress_callback)
    doc = media.document
    size = int(getattr(doc, "size", 0) or 0)
    part_size = 256 * 1024
    if size < part_size * 2 or not size:
        return await client.download_media(msg, file=target, progress_callback=progress_callback)
    location = InputDocumentFileLocation(
        id=doc.id, access_hash=doc.access_hash, file_reference=doc.file_reference, thumb_size="")
    msg_data = (msg.input_chat, msg.id) if getattr(msg, "input_chat", None) else None
    nparts = max(1, min(parts, (size + part_size - 1) // part_size))
    helpers.ensure_parent_dir_exists(target)
    f = open(target, "wb")
    try:
        f.truncate(size)
    except OSError:
        pass
    written = [0]
    write_lock = asyncio.Lock()

    async def _part(idx):
        offset = idx * part_size
        try:
            async for chunk in client._iter_download(
                    location, offset=offset, stride=part_size * nparts,
                    chunk_size=part_size, request_size=part_size,
                    file_size=size, msg_data=msg_data):
                async with write_lock:
                    f.seek(offset)
                    f.write(chunk)
                    offset += len(chunk)
                    written[0] += len(chunk)
                    if progress_callback:
                        try:
                            r = progress_callback(written[0], size)
                            if asyncio.iscoroutine(r):
                                await r
                        except Exception:
                            pass
        except Exception:
            raise

    try:
        await asyncio.gather(*[_part(i) for i in range(nparts)])
    except Exception:
        f.close()
        try:
            os.remove(target)
        except OSError:
            pass
        raise
    f.close()
    return target


async def _stream_parallel_head(client, msg, pipe, parts_n=16, ahead=24):
    """在线流：全程 N 路并行取分片，按序写进播放管道。
    取数受 ahead 窗口限制，写侧按分片序号排队，首字节和持续吞吐都吃满并行带宽。"""
    from telethon import types as _types
    from telethon.tl.types import InputDocumentFileLocation

    media = getattr(msg, "media", None)
    if not isinstance(media, _types.MessageMediaDocument) or not media.document:
        await client.download_media(msg, file=pipe)
        return
    doc = media.document
    size = int(getattr(doc, "size", 0) or 0)
    part_size = 256 * 1024
    if size < part_size * 2 or not size:
        await client.download_media(msg, file=pipe)
        return
    location = InputDocumentFileLocation(
        id=doc.id, access_hash=doc.access_hash, file_reference=doc.file_reference, thumb_size="")
    msg_data = (msg.input_chat, msg.id) if getattr(msg, "input_chat", None) else None
    total = max(1, (size + part_size - 1) // part_size)
    nparts = max(1, min(parts_n, total))
    chunks = {}
    events = [asyncio.Event() for _ in range(total)]
    sem = asyncio.Semaphore(ahead)

    async def _fetch(i):
        # stride 方案：fetcher i 负责分片 i, i+nparts, i+2*nparts...，按序设事件
        k = i
        async with sem:
            try:
                async for chunk in client._iter_download(
                        location, offset=i * part_size, stride=part_size * nparts,
                        chunk_size=part_size, request_size=part_size,
                        file_size=size, msg_data=msg_data):
                    chunks[k] = chunk
                    events[k].set()
                    k += nparts
            except Exception:
                for j in range(i, total, nparts):
                    events[j].set()
                raise

    async def _writer():
        for i in range(total):
            await events[i].wait()  # py3.13 移除了 await Event，得用 wait()
            if i in chunks:
                pipe.write(chunks[i])
                chunks.pop(i, None)

    writer = asyncio.ensure_future(_writer())
    fetchers = [asyncio.ensure_future(_fetch(i)) for i in range(nparts)]
    try:
        await writer
    finally:
        for t in fetchers:
            if not t.done():
                t.cancel()
        await asyncio.gather(*fetchers, return_exceptions=True)


async def _fetch_msg(client, cid, mid, topic=None):
    """取消息：ids 直取搜不到论坛 topic 里的消息（返回 None），
    兜底用 GetRepliesRequest 按话题根消息 + id 窗口找；topic 未知就逐话题找。"""
    msg = await client.get_messages(PeerChannel(cid), ids=mid)
    if msg is not None:
        return msg
    peer = PeerChannel(cid)

    async def _topic_root(tv):
        """GetRepliesRequest 要话题根消息 id，不是话题 id：先镜像后论坛话题表。"""
        try:
            mir = _mirror_load(cid)
            for t in mir.get("topics") or []:
                if t.get("id") == tv and t.get("top_message"):
                    return int(t["top_message"])
        except Exception:
            pass
        try:
            offset = 0
            while True:
                ft = await client(GetForumTopicsRequest(
                    peer=peer, offset_date=None, offset_id=0, offset_topic=offset, limit=100))
                page = [t for t in (ft.topics or []) if not getattr(t, "hidden", False)]
                for t in page:
                    if t.id == tv:
                        return int(getattr(t, "top_message", 0) or 0)
                if len(page) < 100:
                    break
                offset = page[-1].id
        except Exception:
            pass
        return tv

    async def _in_topic(tv):
        root = await _topic_root(tv)
        try:
            res = await client(GetRepliesRequest(
                peer=peer, msg_id=root, offset_id=0,
                max_id=mid + 1, min_id=mid - 1, limit=10))
        except Exception:
            return None
        for m in (getattr(res, "messages", None) or []):
            if m.id == mid:
                return m
        return None

    if topic:
        return await _in_topic(int(topic))
    try:
        offset = 0
        while True:
            ft = await client(GetForumTopicsRequest(
                peer=peer, offset_date=None, offset_id=0, offset_topic=offset, limit=100))
            page = [t for t in (ft.topics or []) if not getattr(t, "hidden", False)]
            for t in page:
                m = await _in_topic(t.id)
                if m is not None:
                    return m
            if len(page) < 100:
                break
            offset = page[-1].id
    except Exception:
        pass
    return None


async def _worker_main():
    """独立连接 worker：自有 loop + 自有 telethon client，5 路真并行。"""
    from opentele2.tl import TelegramClient as OpenteleClient
    from opentele2.api import API

    async def _connect():
        with open(SKILL_SESSION, "r", encoding="utf-8") as f:
            s = f.read().strip()
        c = OpenteleClient(StringSession(s), api=API.TelegramDesktop, proxy=detect_proxy())
        await c.connect()
        return c

    cl = None
    while True:
        # 监督：session 读取/connect 失败、运行中断线 → 重建自己的 client；
        # 重建失败睡 5s 重来，worker 不再静默死掉
        try:
            if cl is None:
                cl = await _connect()
            elif not cl.is_connected():
                _wlog("worker client disconnected, rebuilding...")
                try:
                    await cl.disconnect()
                except Exception:
                    pass
                cl = await _connect()
            t = await asyncio.to_thread(_q.get)
        except Exception as exc:
            _wlog(f"worker supervise: {type(exc).__name__}: {exc}")
            try:
                if cl is not None:
                    await asyncio.wait_for(cl.disconnect(), 10)
            except Exception:
                pass
            cl = None
            await asyncio.sleep(5)
            continue
        task = None
        try:
            # 队列里混着两种形态：下载任务入队的是任务 id 字符串（/download 与
            # _load_tasks 推的），预取任务才是带 kind 的 dict——这里统一归一成
            # dict，否则字符串在 t.get 上炸掉整个 worker 线程，队列无人消费
            if isinstance(t, str):
                t0 = TASKS.get(t)
                if t0 is None:
                    _q.task_done()
                    continue
                t = {"kind": "dl", "chat": t0.get("chat"), "mid": t0.get("mid"), "id": t}
            kind = t.get("kind")
            _sk = _SKIP.get((t.get("chat"), t.get("mid")))
            if kind in ("pfimg", "pfvid") and _sk and _sk.get("tries", 0) >= 3:
                _pf_pending_dec(t.get("chat"))
                _q.task_done()
                continue
            if kind == "pfvid" and _time.time() < _VPAUSE["until"]:
                _pf_pending_dec(t.get("chat"))
                _q.task_done()
                continue
            _wlog(f"start {kind} {t.get('chat')}_{t.get('mid')}")
        except Exception:
            _q.task_done()
            continue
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
                            # telethon 实际落盘是 p+自动补的扩展名，监控对象
                            # 得覆盖候选路径，否则健康下载也被当成 idle 掐掉
                            sz = 0
                            for cand in _candidate_paths(p):
                                try:
                                    sz = max(sz, os.path.getsize(cand))
                                except OSError:
                                    pass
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
                                # 取舍：cancel 对卡死协程不生效，再给 2s 容忍并
                                # 检查一次（恰好在可 await 点时能自行收尾），不死等；
                                # 仍卡着的成为悬空任务（看门狗逐个踢、自愈重排，有界）
                                await asyncio.sleep(2)
                                if not fut.done():
                                    _wlog(f"  cancel ineffective, task dangling {cid}_{mid}")
                                _remove_partial(p)
                                break
                        # 总上限按文件体量估（300KB/s 假设），地板 10 分钟天花板 40 分钟
                        if not cancelled:
                            _cap = int(min(2400, max(600, _msg_size(msg) / 300000))) if _msg_size(msg) else 600
                            await asyncio.wait_for(fut, _cap)
                except Exception:
                    ok = False
                    # 残件按候选扩展名清（telethon 落盘带自动补的扩展名）
                    _remove_partial(p)
                if ok:
                    # telethon 实际落盘可能是 p.jpg/p.mp4 等带扩展名路径；
                    # _media_existing 按 _MEDIA_EXTS 候选查找，已兼容，无需 rename
                    _SKIP.pop((cid, mid), None)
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
                _pf_pending_dec(cid)
            else:
                with _TASKS_LOCK:
                    task = TASKS.get(t["id"])
                if not task:
                    continue
                with _TASKS_LOCK:
                    task["status"] = "downloading"
                    task["progress"] = 0
                _save_tasks()
                msg = await _fetch_msg(cl, task["chat"], task["mid"], task.get("topic"))
                out = task.get("out") or CACHE
                os.makedirs(out, exist_ok=True)
                # 任务名可能来自 document 属性（历史任务未消毒）：兜底 containment 校验
                target = _safe_target(out, task["name"], f"{task['chat']}_{task['mid']}")

                def cb(cur, total, _t=task):
                    with _TASKS_LOCK:
                        _t["done"] = cur
                        _t["total"] = total
                        _t["progress"] = (cur / total) if total else 0

                path = await _download_parallel(cl, msg, target, progress_callback=cb,
                                                parts=int(os.environ.get("TGVIEW_DL_PARTS", "16")))
                # 完验：残件不再假 done（重试短路/浪费流量的根因）
                _ok, _reason = _verify_media(path)
                if not _ok:
                    _wlog(f"  verify-fail {t.get('chat')}_{t.get('mid')}: {_reason}")
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    with _TASKS_LOCK:
                        task["status"] = "error"
                        task["message"] = "完整性校验失败: %s" % _reason
                    continue
                with _TASKS_LOCK:
                    task["status"] = "done"
                    task["path"] = path
                    task["size"] = os.path.getsize(path)
                    task["progress"] = 1
                    task["message"] = ""
        except Exception as exc:
            _wlog(f"  exc {t.get('chat')}_{t.get('mid')} {type(exc).__name__}: {exc}"[:160])
            if task is not None:
                with _TASKS_LOCK:
                    task["status"] = "error"
                    task["message"] = f"{type(exc).__name__}: {exc}"[:200]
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
                _pf_pending_add(cid)
                _wlog(f"  heal requeue {cid}_{mid} try={v.get('tries', 0) + 1}")
        except Exception:
            pass


# 自愈重排已停用：预抓手动化后不再后台重排旧跳过任务（2026-12-26）
# threading.Thread(target=_self_heal, daemon=True).start()


def _worker():
    # 线程级兜底：_worker_main 整体崩掉（如 finally 里落盘炸）也睡 5s 重来，
    # 不让 5 个 worker 静默死光后 _q 永无人消费
    while True:
        try:
            asyncio.run(_worker_main())
        except Exception as exc:
            _wlog(f"worker thread died: {type(exc).__name__}: {exc}")
            _time.sleep(5)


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


def _raise_window_for_pid(pid, timeout=3.0):
    """子进程窗口出现后顶到最前：Popen 父进程无前景权时，Windows 前景锁会把
    新窗口压在旧 VLC/DSH 后面。借当前前景线程的输入权再 SetForegroundWindow。"""
    if sys.platform != "win32" or not pid:
        return
    try:
        import ctypes
        import ctypes.wintypes as _w

        user32 = ctypes.windll.user32
        CB = ctypes.WINFUNCTYPE(ctypes.c_bool, _w.HWND, _w.LPARAM)

        def _find():
            found = []

            def _cb(hwnd, _):
                if user32.IsWindowVisible(hwnd):
                    p = _w.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                    if p.value == pid:
                        t = ctypes.create_unicode_buffer(200)
                        user32.GetWindowTextW(hwnd, t, 200)
                        if "VLC media player" in t.value:
                            found.append(hwnd)
                return True

            user32.EnumWindows(CB(_cb), 0)
            return found

        deadline = _time.time() + timeout
        while _time.time() < deadline:
            for hwnd in _find():
                for _ in range(3):
                    fg = user32.GetForegroundWindow()
                    fg_tid = user32.GetWindowThreadProcessId(fg, None)
                    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
                    try:
                        if fg_tid and tgt_tid and fg_tid != tgt_tid:
                            user32.AttachThreadInput(fg_tid, tgt_tid, True)
                            try:
                                user32.SetForegroundWindow(hwnd)
                            finally:
                                user32.AttachThreadInput(fg_tid, tgt_tid, False)
                        else:
                            user32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
                    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002)
                    if user32.GetForegroundWindow() == hwnd:
                        return
                    _time.sleep(0.3)
                return
            _time.sleep(0.1)
    except Exception:
        pass


_loop = asyncio.new_event_loop()


def _run_loop():
    asyncio.set_event_loop(_loop)
    _loop.run_forever()


threading.Thread(target=_run_loop, daemon=True).start()

_client = None
_client_lock = threading.Lock()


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
    with _client_lock:
        if _client is not None:
            if _client.is_connected():
                return _client
            # 长连接已断（telethon sender._user_connected=False）：
            # 旧客户端作废，从会话串重建，避免"死客户端一直复用"
            print("[tgview] telegram client disconnected, rebuilding...", flush=True)
            try:
                asyncio.run_coroutine_threadsafe(_client.disconnect(), _loop).result(15)
            except Exception as exc:
                print(f"[tgview] disconnect old client failed: {exc}", flush=True)
            _client = None
        with open(SKILL_SESSION, "r", encoding="utf-8") as f:
            s = f.read().strip()
        from opentele2.tl import TelegramClient as OpenteleClient
        from opentele2.api import API

        _client = OpenteleClient(
            StringSession(s), api=API.TelegramDesktop, proxy=detect_proxy()
        )
        asyncio.run_coroutine_threadsafe(_client.connect(), _loop).result(60)
        print("[tgview] telegram client connected", flush=True)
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
    # 同目标路径并发下载串行化（锁内 double-check，防交错写半截文件）
    with _dl_lock_for(target):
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


def _dl_topic_of(cid, mid):
    """镜像反查消息所属子分组:返回 (topic_id, topic_title),查不到 (None, None)。"""
    try:
        mir = _mirror_load(cid)
    except Exception:
        return (None, None)
    msgs = mir.get("msgs") or {}
    for k, rows in msgs.items():
        ks = str(k)
        if ks == "all":
            continue  # 主消息流 mkey:不带话题归属
        for r in rows or []:
            if r.get("id") == mid:
                tid = int(ks)  # 话题 mkey 是裸话题 id(镜像按会话存文件)
                for t in mir.get("topics") or []:
                    if t.get("id") == tid:
                        return (tid, t.get("title") or "")
                return (tid, "")
    return (None, None)


def _dl_meta_of(msg):
    """下载任务元信息:时长/宽高/标题首行,供下载面板展示。"""
    dur = w = h = None
    media = getattr(msg, "media", None)
    mk = type(media).__name__ if media is not None else ""
    if mk == "MessageMediaVideo":
        v = getattr(media, "video", None)
        if v is not None:
            dur = getattr(v, "duration", None)
            w = getattr(v, "width", None)
            h = getattr(v, "height", None)
    elif mk == "MessageMediaDocument":
        for a in (getattr(getattr(media, "document", None), "attributes", None) or []):
            if type(a).__name__ == "DocumentAttributeVideo":
                dur = getattr(a, "duration", None)
                w = getattr(a, "w", None)
                h = getattr(a, "h", None)
                break
    title = ""
    t = txt(getattr(msg, "text", None)) or ""
    if t.strip():
        title = t.strip().splitlines()[0][:80]
    return dur, w, h, title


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
            # 文档型视频(资源频道的大头)时长/分辨率在 DocumentAttributeVideo 里
            for a in (getattr(doc, "attributes", None) or []):
                if type(a).__name__ == "DocumentAttributeVideo":
                    meta["duration"] = getattr(a, "duration", None)
                    meta["w"] = getattr(a, "w", None)
                    meta["h"] = getattr(a, "h", None)
                    break
        elif kind == "MessageMediaPhoto":
            meta.update({"mime": "image/jpeg", "size": photo_size(m.media.photo)})
            # 照片真实宽高:前端用它预留 aspect-ratio,懒加载图不撑塌 masonry 布局
            _sz = getattr(getattr(m.media, "photo", None), "sizes", None) or []
            if _sz:
                _big = max(
                    _sz,
                    key=lambda s: (getattr(s, "width", 0) or 0) * (getattr(s, "height", 0) or 0),
                )
                meta["w"] = getattr(_big, "width", None)
                meta["h"] = getattr(_big, "height", None)
        elif kind == "MessageMediaWebPage":
            # 链接预览：url/title/site 在 webpage 对象里，消息正文可能为空
            wp = getattr(m.media, "webpage", None)
            if wp is not None:
                meta.update({
                    "url": getattr(wp, "url", None) or "",
                    "title": txt(getattr(wp, "title", ""))[:120],
                    "site": txt(getattr(wp, "site_name", "")),
                })
        row["media"] = meta
    if not row["text"] and (row.get("media") or {}).get("url"):
        # 正文为空的链接消息（GetReplies 场景常见）：用预览 url 兜底，别渲染空气泡
        row["text"] = row["media"]["url"]
    if quote_orig is not None:
        qm = getattr(quote_orig, "media", None)
        qkind = type(qm).__name__ if qm is not None else None
        qmime = None
        if qkind == "MessageMediaDocument":
            qmime = getattr(getattr(qm, "document", None), "mime_type", None)
        qt = txt(quote_orig.text)
        # 话题创建服务消息:正文空但标题在 action 上,取出来当引用内容
        act = getattr(quote_orig, "action", None)
        if not qt and type(act).__name__ == "MessageActionTopicCreate":
            qt = txt(getattr(act, "title", None))
        row["quote"] = {
            "mid": getattr(quote_orig, "id", None),
            "kind": qkind,
            "mime": qmime,
            "text": (qt or "")[:160],
        }
    return row


# 流缓存填充 single-flight：seek 请求在这里等渐进流或后台填充完成
_FILL_LOCK = threading.Lock()
_FILLS = {}
_DBG_LOCK = threading.Lock()


def _dbg_append(body):
    with _DBG_LOCK:
        with open(os.path.join(CACHE, "dbg.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(body, ensure_ascii=False) + "\n")


def _signal_stream_fill(key, ok):
    with _FILL_LOCK:
        fill = _FILLS.get(key)
    if fill is not None:
        fill["event"].set()


def _fill_stream_cache(cid, mid, key):
    """后台填流缓存（.part → 转正 + meta），完成后通知 seek 等待者。"""
    cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
    meta_path = cache_path + ".meta"
    part_path = cache_path + ".part"
    ok = False
    try:
        if os.path.exists(cache_path) and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8-sig") as f:
                    meta = json.load(f)
                ok = os.path.getsize(cache_path) == int(meta.get("size", -1))
            except Exception:
                ok = False
        if not ok:
            client = get_client()
            msg = call(_fetch_msg(client, cid, mid), 120)
            mime = "video/mp4"
            size = None
            media = getattr(msg, "media", None)
            if type(media).__name__ == "MessageMediaDocument":
                mime = media.document.mime_type or "video/mp4"
                size = getattr(media.document, "size", None)
            elif type(media).__name__ == "MessageMediaVideo":
                size = getattr(media.video, "size", None)
            os.makedirs(STREAM_DIR, exist_ok=True)
            # 并行分片下载（与渐进式播放同款 16 路），不再单路 download_media：
            # 单路实测 111MB 约 97s，并行约 7s。_download_parallel 失败会删残件并抛错。
            call(_download_parallel(client, msg, part_path, parts=16), 900)
            if size and os.path.getsize(part_path) != int(size):
                raise IOError(f"stream fill size mismatch: {os.path.getsize(part_path)} != {size}")
            os.replace(part_path, cache_path)
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"size": os.path.getsize(cache_path), "mime": mime}, f)
            try:
                _evict_streams_to_cap()
            except Exception:
                pass
            ok = True
    except Exception:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
    finally:
        _signal_stream_fill(key, ok)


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
            # 只支持单段区间；bytes=-N 是最后 N 字节；多段/解析失败/无法取样的
            # 形态一律回退 200 全量，别算错 Content-Length
            span = None  # (start, end) 闭区间；None → 200 全量
            if rng and rng.startswith("bytes=") and total > 0:
                spec = rng[len("bytes="):].strip()
                if spec and "," not in spec:
                    try:
                        if spec.startswith("-"):
                            n = int(spec[1:])
                            if n > 0:
                                span = (max(0, total - n), total - 1)
                        elif "-" in spec:
                            a, _, b = spec.partition("-")
                            start = int(a) if a.strip() else 0
                            end = int(b) if b.strip() else total - 1
                            if 0 <= start <= end and start < total:
                                span = (start, min(end, total - 1))
                    except ValueError:
                        span = None
            if span:
                start, end = span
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

    def _serve_stream_range(self, cid, mid, start, wait_s=600):
        """Range seek 请求：single-flight 等流缓存填好后从盘上服务 206。
        服务成功返回 True；超时/失败返回 False，调用方回落全量流。"""
        cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
        meta_path = cache_path + ".meta"
        key = f"{cid}_{mid}"
        with _FILL_LOCK:
            fill = _FILLS.get(key)
            if fill is None:
                fill = {"event": threading.Event()}
                _FILLS[key] = fill
                kick = True
            else:
                kick = False
        if kick:
            threading.Thread(target=_fill_stream_cache, args=(cid, mid, key),
                             daemon=True, name="tgfill").start()
        fill["event"].wait(wait_s)
        if not (os.path.exists(cache_path) and os.path.exists(meta_path)):
            return False
        try:
            with open(meta_path, "r", encoding="utf-8-sig") as f:
                meta = json.load(f)
            if os.path.getsize(cache_path) == int(meta.get("size", -1)):
                self._serve_file(cache_path, meta.get("mime") or "video/mp4")
                return True
        except Exception:
            pass
        return False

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
        # 按需取 client：纯本地端点（/downloads、/cache/*、/prefetch*、/file）
        # 不被迫连 Telegram；需要 Telegram 的分支在 try 内取，异常回 JSON 500
        client = None
        try:
            if u.path == "/filters":
                client = get_client()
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
                fresh = (q.get("fresh", ["0"])[0] == "1")
                mir = _mirror_load(0)
                out_rows = mir.get("dialogs") or []
                ban = _banned()
                if out_rows and not fresh:
                    # 镜像秒回（和 /topics 同款）：实时链路挂死时列表不卡，
                    # 后台 8s 短超时刷新；folder 过滤镜像模式下跳过
                    if ban:
                        for r in out_rows:
                            r["banned"] = r["id"] in ban
                    self._send(out_rows)

                    def _bg_dialogs():
                        try:
                            client = get_client()
                            full = [dialog_row(d) for d in call(client.get_dialogs(limit=limit), 8)]
                            if full:
                                with _MIRROR_LOCK:
                                    mir2 = _mirror_load(0)
                                    mir2["dialogs"] = full
                                    _mirror_save(0, mir2)
                        except Exception:
                            pass

                    threading.Thread(target=_bg_dialogs, daemon=True).start()
                    return
                # 镜像空才走实时；folder 过滤只在响应前做，不回写污染镜像
                client = get_client()
                try:
                    full = [dialog_row(d) for d in call(client.get_dialogs(limit=limit), 4)]
                    with _MIRROR_LOCK:
                        mir2 = _mirror_load(0)
                        mir2["dialogs"] = full
                        _mirror_save(0, mir2)
                    out_rows = full
                    if ban:
                        for r in out_rows:
                            r["banned"] = r["id"] in ban
                    if folder:
                        f = call(client(GetDialogFiltersRequest()), 5)
                        flt = next((x for x in (f.filters or [])
                                    if getattr(x, "id", None) is not None and str(x.id) == folder), None)
                        if flt is not None:
                            inc = set(peer_ids(getattr(flt, "include_peers", None)))
                            exc = set(peer_ids(getattr(flt, "exclude_peers", None)))
                            out_rows = [r for r in out_rows if r["id"] in inc and r["id"] not in exc]
                    self._send(out_rows)
                except Exception:
                    if not out_rows:
                        raise
            elif u.path == "/channel":
                cid = int(q["id"][0])
                if cid in _banned():
                    t = ""
                    for d in (_mirror_load(0).get("dialogs") or []):
                        if d.get("id") == cid:
                            t = d.get("title") or ""
                            break
                    self._send({"id": cid, "title": t or f"#{cid}",
                                "participants": None,
                                "about": "频道被封，仅本地缓存"})
                    return
                client = get_client()
                ent = call(client.get_entity(PeerChannel(cid)))
                full = call(client(GetFullChannelRequest(ent)))
                fc = full.full_chat
                self._send({"id": cid, "title": txt(ent.title),
                            "participants": getattr(fc, "participants_count", None),
                            "about": txt(getattr(fc, "about", ""))})
            elif u.path == "/messages":
                cid = int(q["id"][0])
                if cid in _banned():
                    # 被封频道：纯本地缓存镜像，不碰 Telegram、不后台刷新
                    limit = int(q.get("limit", ["30"])[0])
                    topic = q.get("topic", [None])[0]
                    before = q.get("before_id", [None])[0]
                    mkey = str(topic) if topic else "all"
                    rows = (_mirror_load(cid).get("msgs") or {}).get(mkey) or []
                    if before:
                        rows = [r for r in rows if r["id"] < int(before)]
                    self._send(rows[-limit:])
                    return
                client = get_client()
                limit = int(q.get("limit", ["30"])[0])
                # 翻页取更早：telethon 的 _init 里 offset_id = max(offset_id, max_id)
                # 要求两者同为 int 或同为 None，故两个都传同一个值
                before = q.get("before_id", [None])[0]
                kw = {}
                if before:
                    v = int(before)
                    kw = {"offset_id": v, "max_id": v}

                topic = q.get("topic", [None])[0]
                # dir=old：从频道最早的消息开始正向翻页（after_id 之后的下一块）
                dir_old = q.get("dir", [""])[0] == "old"
                after = q.get("after_id", [None])[0]
                # quotes=0：整批加载跳过引用抓取（引用是逐消息 RPC，全量历史时是最大延迟源）
                want_quotes = q.get("quotes", ["1"])[0] != "0"

                # topic + dir=old：最旧优先。GetReplies 只支持向后翻页,
                # 首开反向遍历全量缓存进镜像,之后各页直接走镜像。
                if topic and dir_old:
                    try:
                        self._send(
                            _topic_oldest_first(cid, int(topic), limit, int(after) if after else None)
                        )
                    except Exception:
                        # 遍历挂死:哨兵对象(客户端区分"瞬时失败"与"真空"),别 500
                        self._send({"failed": True})
                    return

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
                            # GetReplies 回的是新→旧;会话流要旧→新
                            msgs.reverse()
                        except Exception:
                            # 区分两种失败：False=瞬时故障(客户端会重试),None=话题真没了(空态)
                            return (False, None)
                    else:
                        if dir_old:
                            # reverse=True 从最早开始；min_id 之后取下一块，天然旧→新
                            if after:
                                msgs = list(await client.get_messages(
                                    PeerChannel(cid), min_id=int(after), limit=limit, reverse=True))
                            else:
                                msgs = list(await client.get_messages(
                                    PeerChannel(cid), limit=limit, reverse=True))
                        else:
                            msgs = list(await client.get_messages(PeerChannel(cid), limit=limit, **kw))
                            # telethon 回的是新→旧；会话流要旧→新
                            msgs.reverse()

                    # quote 抓取限流：并发 8（原来整页无上限 gather），单条 5s 超时
                    _quote_sem = asyncio.Semaphore(8)

                    async def _quote(m):
                        rid = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
                        if not rid:
                            return None
                        async with _quote_sem:
                            try:
                                return await asyncio.wait_for(
                                    client.get_messages(m.peer_id, ids=rid), 5
                                )
                            except Exception:
                                return None

                    if want_quotes:
                        quotes = await asyncio.gather(*(_quote(m) for m in msgs))
                    else:
                        quotes = [None] * len(msgs)
                    return msgs, quotes

                mir = _mirror_load(cid)
                mkey = str(topic) if topic else "all"

                def _merge_rows(rows):
                    # 镜像优先后，合并不再受 scope 门槛（scope 只管预抓落盘）：
                    # 否则 scope 为空时后台刷新永远写不回，打开永远是旧数据
                    with _MIRROR_LOCK:
                        mir2 = _mirror_load(cid)
                        store = mir2.setdefault("msgs", {})
                        old = {r["id"]: r for r in (store.get(mkey) or [])}
                        for r in rows:
                            oldr = old.get(r["id"])
                            if oldr and not r.get("quote") and oldr.get("quote"):
                                r["quote"] = oldr["quote"]
                            old[r["id"]] = r
                        store[mkey] = [old[k] for k in sorted(old)][-3000:]
                        mir2["msgs"] = store
                        _mirror_save(cid, mir2)
                    if _chat_in_scope(client, cid):
                        try:
                            _maybe_prefetch(client, cid)
                        except Exception:
                            pass

                def _build_rows(msgs, quotes):
                    rows = [msg_row(m, orig) for m, orig in zip(msgs, quotes)]
                    if want_quotes:
                        starter_title = {
                            t.get("top_message"): t.get("title")
                            for t in (mir.get("topics") or [])
                            if t.get("top_message")
                        }
                        if starter_title:
                            for r in rows:
                                q = r.get("quote")
                                if isinstance(q, dict) and not q.get("text") and not q.get("kind"):
                                    t = starter_title.get(q.get("mid"))
                                    if t:
                                        q["text"] = t[:160]
                    return rows

                def _refresh_in_bg():
                    key = f"{cid}:{mkey}"
                    with _MSG_REFRESH_LOCK:
                        if key in _MSG_REFRESHING:
                            return
                        _MSG_REFRESHING.add(key)

                    def _run():
                        try:
                            msgs, quotes = call(_fetch(), 25)
                            if msgs and msgs is not False:
                                _merge_rows(_build_rows(msgs, quotes))
                        except Exception:
                            pass
                        finally:
                            with _MSG_REFRESH_LOCK:
                                _MSG_REFRESHING.discard(key)

                    threading.Thread(target=_run, daemon=True).start()

                # 镜像优先：本地已有就先秒回，后台再去 Telegram 刷新合并。
                # 原来每次打开都先等 RPC（100 条 + 逐条抓引用实测 25s），镜像只当兜底。
                _cached0 = (mir.get("msgs") or {}).get(mkey) or []
                if _cached0:
                    if not before:
                        self._send(_cached0[-limit:])
                        _refresh_in_bg()
                        return
                    _older = [r for r in _cached0 if r["id"] < int(before)]
                    if _older:
                        self._send(_older[-limit:])
                        return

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
                    # 25s 封顶:Telegram 风暴期挂住的请求别拖着面板,超时走镜像兜底
                    msgs, quotes = call(_fetch(), 25)
                except Exception:
                    if _send_cached():
                        return
                    # 镜像也没兜底(风暴超时等瞬时失败):哨兵对象,客户端自动重试
                    self._send({"failed": True})
                    return
                if msgs is None:
                    if _send_cached():
                        return
                    self._send([])
                    return
                if msgs is False:
                    # 瞬时故障且镜像无兜底:哨兵让客户端自动重试,别显示空态卡死
                    if _send_cached():
                        return
                    self._send({"failed": True})
                    return
                rows = _build_rows(msgs, quotes)
                _merge_rows(rows)
                self._send(rows)

            elif u.path == "/media":
                cid = int(q["chat"][0])
                mid = int(q["id"][0])
                os.makedirs(CACHE, exist_ok=True)
                # 本地命中(根缓存 → bulk 归档)不碰 Telegram：
                # 实时连接挂着时 get_client 会陪等 60s，缓存命中白等
                path = _media_existing(cid, mid) or _bulk_lookup(cid, mid)
                if not path:
                    if cid in _banned():
                        self._send({"error": "not cached (banned channel, cache-only)"}, 404)
                        return
                    client = get_client()
                    msg = call(_fetch_msg(client, cid, mid, q.get("topic", [None])[0]))
                    # 落 CACHE 规范名（telethon 会补扩展名，_media_existing 兼容）；
                    # 原来 file=None 落到 CWD：不匹配 {cid}_{mid} 命名，下次仍 miss
                    path = call(client.download_media(
                        msg, file=os.path.join(CACHE, f"{cid}_{mid}")
                    ))
                size = os.path.getsize(path)
                self._send({"path": path, "size": size})
            elif u.path == "/topics":
                cid = int(q["id"][0])
                mir = _mirror_load(cid)

                def _parse_topics(ft):
                    return [
                        {
                            "id": t.id,
                            "title": txt(getattr(t, "title", None)) or f"话题 {t.id}",
                            "top_message": getattr(t, "top_message", None),
                        }
                        for t in (ft.topics or [])
                        if not getattr(t, "hidden", False)
                    ]

                def _mark_cached(rows):
                    # 分组列表带本地缓存标识：镜像里有这个分组的行才算有
                    store = mir.get("msgs") or {}
                    for r in rows:
                        n = len(store.get(str(r["id"])) or [])
                        r["cached"] = n > 0
                        r["cached_rows"] = n
                    return rows

                def _save_topics(rows):
                    with _MIRROR_LOCK:
                        mir2 = _mirror_load(cid)
                        mir2["topics"] = rows
                        _mirror_save(cid, mir2)

                cached_topics = mir.get("topics") or []
                if cached_topics:
                    # 镜像秒回（和 /dialogs 同款 stale-while-revalidate），
                    # 后台 12s 短超时刷新；限流挂死时面板照显分组
                    _store = mir.get("msgs") or {}
                    _rows = cached_topics
                    if cid in _banned():
                        # 被封频道：没缓存的分组拉不回也打不开，直接不显示
                        # （镜像名单不动，解禁或补抓后自动回来）
                        _rows = [r for r in cached_topics if _store.get(str(r["id"]))]
                    self._send(_mark_cached(_rows))
                    if cid in _banned():
                        return

                    def _bg_refresh():
                        try:
                            client = get_client()
                            ft = call(
                                client(GetForumTopicsRequest(
                                    peer=PeerChannel(cid), offset_date=None,
                                    offset_id=0, offset_topic=0, limit=100)), 12)
                            rows = _parse_topics(ft)
                            if rows:
                                _save_topics(rows)
                        except Exception:
                            pass

                    threading.Thread(target=_bg_refresh, daemon=True).start()
                    return
                if cid in _banned():
                    # 被封且镜像没存过分组：没东西可显，别去碰实时连接
                    self._send([])
                    return
                # 镜像没存过：实时短超时取一次；失败回空列表别 500
                try:
                    client = get_client()
                    ft = call(
                        client(GetForumTopicsRequest(
                            peer=PeerChannel(cid), offset_date=None,
                            offset_id=0, offset_topic=0, limit=100)), 12)
                    rows = _parse_topics(ft)
                    if _chat_in_scope(client, cid) and rows:
                        _save_topics(rows)
                    self._send(_mark_cached(rows))
                except Exception:
                    self._send([])
            elif u.path == "/downloads":
                with _TASKS_LOCK:
                    rows = sorted(TASKS.values(), key=lambda t: -t.get("created", 0))
                # 老任务补来源子分组(镜像反查);时长等元信息入队时已存,缺的留空
                mir_cache = {}
                for t in rows:
                    if "topic" not in t:
                        cid = t.get("chat")
                        if cid not in mir_cache:
                            mir_cache[cid] = _dl_topic_of(cid, t.get("mid"))
                        t["topic"], t["topic_title"] = mir_cache[cid]
                self._send(rows)
            elif u.path == "/cached-videos":
                self._send(_cached_videos())
            elif u.path == "/cache/stats":
                self._send(_cache_stats_cached())
            elif u.path == "/banned":
                self._send(sorted(_banned()))
            elif u.path == "/queue":
                self._send(_queue_snapshot())
            elif u.path == "/cachedvids":
                name = (q.get("name", [""])[0] or "").strip()
                try:
                    lim = min(int(q.get("limit", ["300"])[0]), 500)
                except Exception:
                    lim = 300
                out = []
                if os.path.isdir(BULK_ROOT):
                    for dirpath, _dn, fnames in os.walk(BULK_ROOT):
                        rel = os.path.relpath(dirpath, BULK_ROOT)
                        parts = rel.split(os.sep) if rel and rel != "." else []
                        title = parts[0] if parts else ""
                        for fn in fnames:
                            if os.path.splitext(fn)[1].lower() not in _VIDEO_EXTS:
                                continue
                            if name and name not in fn and name not in title:
                                continue
                            fp = os.path.join(dirpath, fn)
                            try:
                                st = os.stat(fp)
                            except OSError:
                                continue
                            m = re.match(r"^(\d+)_", fn)
                            if not _TITLE_CID_MEM:
                                _TITLE_CID_MEM.update(_title_cid_map())
                            out.append({
                                "path": fp, "name": fn, "title": title,
                                "chat": _TITLE_CID_MEM.get(title),
                                "mid": int(m.group(1)) if m else None,
                                "size": st.st_size, "mtime": st.st_mtime,
                            })
                out.sort(key=lambda x: -x["mtime"])
                self._send(out[:lim])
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
                doc = _scope_load()
                self._send({"ids": doc["ids"], "defaultTitles": DEFAULT_SCOPE_TITLES,
                            "titles": doc.get("titles") or {}, "ts": doc.get("ts") or 0})
            elif u.path == "/avatar":
                client = get_client()
                pid = int(q["id"][0])
                os.makedirs(AVATARS, exist_ok=True)
                target = os.path.join(AVATARS, f"{pid}.jpg")
                if not (os.path.exists(target) and os.path.getsize(target) > 0):
                    # 同目标路径并发下载串行化（锁内 double-check）
                    with _dl_lock_for(target):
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
                if cid in _banned():
                    # 被封频道：话题回复只从镜像取（/messages?topic= 落的盘）
                    rows = (_mirror_load(cid).get("msgs") or {}).get(str(mid)) or []
                    self._send(rows)
                    return
                client = get_client()

                async def _t():
                    ent = await client.get_entity(PeerChannel(cid))
                    post = await _fetch_msg(client, cid, mid, q.get("topic", [None])[0])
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
                    # GetReplies 回的消息是残缺的（正文空/媒体丢），
                    # 只取 id，再用 get_messages 逐条拉全量——和主消息流同一条路
                    ids = [getattr(x, "id", None) for x in (res.messages or [])
                           if getattr(x, "id", None)]

                    async def _full(mid_):
                        try:
                            return await client.get_messages(peer, ids=mid_)
                        except Exception:
                            return None

                    fetched = await asyncio.gather(*(_full(i) for i in ids))
                    tmsgs = [x for x in fetched if x is not None]

                    async def _quote(m):
                        rid = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
                        if not rid:
                            return None
                        try:
                            return await client.get_messages(m.peer_id, ids=rid)
                        except Exception:
                            return None

                    tquotes = await asyncio.gather(*(_quote(m) for m in tmsgs))
                    return linked, tmsgs, tquotes

                mir = _mirror_load(cid)
                rows_out = None
                try:
                    got = call(_t(), 120)
                except Exception:
                    got = None
                if got:
                    linked, tmsgs, tquotes = got
                    paired = sorted(zip(tmsgs, tquotes), key=lambda p: p[0].id)
                    rows_out = {"chat": linked, "rows": [msg_row(m, q) for m, q in paired]}
                    if _chat_in_scope(client, cid):
                        with _MIRROR_LOCK:
                            mir2 = _mirror_load(cid)
                            store = mir2.setdefault("threads", {})
                            store[str(mid)] = rows_out
                            # 每频道最多留 50 个话题：超了删最旧（dict 插入序）
                            if len(store) > 50:
                                for k in list(store.keys())[:len(store) - 50]:
                                    del store[k]
                            mir2["threads"] = store
                            _mirror_save(cid, mir2)
                else:
                    rows_out = (mir.get("threads") or {}).get(str(mid))
                if not rows_out:
                    self._send({"error": "no discussion"}, 404)
                    return
                self._send(rows_out)
            elif u.path == "/linkpost":
                client = get_client()
                # 评论里的 t.me 帖子链接 → 拉目标帖子（网页版 INSTANT VIEW 的对应物）
                url = q.get("url", [None])[0] or ""
                # 两路：t.me/c/<数字id>/<mid>（私有频道/群）与 t.me/<username>/<mid>
                m_c = re.match(r"https?://t\.me/c/(\d+)/(\d+)", url)
                m_u = re.match(r"https?://t\.me/([A-Za-z][\w]{3,})/(\d+)", url)
                if m_c:
                    lp_cid = int(m_c.group(1))
                    lp_mid = int(m_c.group(2))
                    lp_key = f"c/{lp_cid}/{lp_mid}"
                elif m_u:
                    lp_username = m_u.group(1)
                    lp_mid = int(m_u.group(2))
                    lp_key = lp_username.lower() + "/" + str(lp_mid)
                else:
                    self._send({"error": "unsupported link"}, 400)
                    return
                hit = _LP_MEM.get(lp_key)
                if hit and _time.monotonic() - hit[0] < 600:
                    self._send(hit[1])
                    return

                async def _lp():
                    if m_c:
                        # t.me/c/<id> 的 id 与 dialog 行 e.id 同基准（不带 -100），
                        # 会话缓存里没有时 get_entity 自然报错 → 外层回 500 JSON
                        ent = await client.get_entity(PeerChannel(lp_cid))
                    else:
                        ent = await client.get_entity(lp_username)
                    post = await client.get_messages(ent, ids=lp_mid)
                    if post is None:
                        return None
                    gid = getattr(post, "grouped_id", None)
                    if gid:
                        # 相册帖：把同组兄弟消息一起拉回来（前后各 15 条窗口内找同 gid）
                        around = await client.get_messages(
                            ent, min_id=max(lp_mid - 15, 1), max_id=lp_mid + 15, limit=50
                        )
                        album = [x for x in around
                                 if getattr(x, "grouped_id", None) == gid]
                        if not any(x.id == post.id for x in album):
                            album.append(post)
                        album.sort(key=lambda x: x.id)
                    else:
                        album = [post]
                    return {
                        "chat": {"id": ent.id, "title": txt(getattr(ent, "title", ""))},
                        "rows": [msg_row(x) for x in album],
                    }

                try:
                    lp_data = call(_lp(), 120)
                except Exception as exc:
                    self._send({"error": f"{type(exc).__name__}: {exc}"[:200]}, 500)
                    return
                if not lp_data:
                    self._send({"error": "post not found"}, 404)
                    return
                _LP_MEM[lp_key] = (_time.monotonic(), lp_data)
                # 写入时顺手清过期项（只查 TTL 不淘汰会无界涨）
                _mn = _time.monotonic()
                for _k in [k for k, v in _LP_MEM.items() if _mn - v[0] >= 600]:
                    del _LP_MEM[k]
                self._send(lp_data)
            elif u.path in ("/thumb", "/thumbimg"):
                cid = int(q["chat"][0])
                mid = int(q["id"][0])
                # 本地缓存优先：命中直接读盘，不碰 client（单次 RPC 约 5s，列表
                # 几十张缩略图全走 RPC 时打开像卡死）
                _cached = os.path.join(CACHE, f"th_{cid}_{mid}.jpg")
                if os.path.exists(_cached) and os.path.getsize(_cached) > 0:
                    if u.path == "/thumb":
                        self._send({"path": _cached, "size": os.path.getsize(_cached)})
                    else:
                        with open(_cached, "rb") as _f:
                            self._raw(_f.read(), "image/jpeg")
                    return
                # th_ 没命中再翻 bulk 归档：图片原片直给，视频抽帧落 th_
                _bp = _bulk_thumb(cid, mid)
                if _bp:
                    if u.path == "/thumb":
                        self._send({"path": _bp, "size": os.path.getsize(_bp)})
                    else:
                        _mime = "image/jpeg" if _bp.lower().endswith((".jpg", ".jpeg")) else {
                            ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
                        }.get(os.path.splitext(_bp)[1].lower(), "application/octet-stream")
                        with open(_bp, "rb") as _f:
                            self._raw(_f.read(), _mime)
                    return
                if cid in _banned():
                    self._send({"error": "no thumbnail (banned channel, cache-only)"}, 404)
                    return
                client = get_client()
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
                    # mime 按扩展名推（原来引用了后面才赋值的 mime → NameError 500）
                    self._serve_file(mp, _mime_from_ext(mp))
                    return
                # bulk 归档命中：标题命名文件经 manifest 索引直读，不走网络
                bp = _bulk_lookup(cid, mid)
                if bp:
                    self._serve_file(bp, _mime_from_ext(bp))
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
                if cid in _banned():
                    self._send({"error": "not cached (banned channel, cache-only)"}, 404)
                    return
                # seek（start>0）：telethon 取不了偏移字节，先 single-flight 并行填流缓存再服务 206。
                # start==0（含 bytes=0- 探测）走渐进式全量流：首字节快，且边播边落盘转正缓存，
                # 不必为开播先等整文件填好。
                _rng = self.headers.get("Range") or ""
                _seek = None
                if _rng.startswith("bytes="):
                    _spec = _rng[6:].strip()
                    if _spec and "," not in _spec and not _spec.startswith("-") and "-" in _spec:
                        _a = _spec.partition("-")[0].strip()
                        if _a.isdigit():
                            _seek = int(_a)
                if _seek is not None and _seek > 0:
                    if self._serve_stream_range(cid, mid, _seek):
                        return
                # 本地三处都 miss 才碰 Telegram：get_client 重建时最多等 60s，
                # 别让本地播放陪等连接
                client = get_client()
                msg = call(_fetch_msg(client, cid, mid, q.get("topic", [None])[0]))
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

                # 播过的视频一律落盘转正为流缓存（不再受 scope 门槛控制）：
                # 下次播放直接走本地 Range 服务，未播过才走在线流。
                part_path = cache_path + ".part"
                cf = open(part_path, "wb")

                class _Pipe:
                    """telethon 逐块回调写进 HTTP 响应 = 渐进式流式播放；同步落盘做流缓存。

                    阻塞写投给本 pipe 专属的守护线程（FIFO 队列保序）：回调发生在
                    共享 _loop 上，客户端暂停/seek 使 TCP 窗口关死时 wfile.write 会阻塞，
                    直接写会把 _loop 上全部 RPC 拖死；守护线程不拦进程退出。
                    """

                    def __init__(self, handler):
                        self.h = handler
                        self._q = _queue.Queue()
                        self._pending = 0
                        threading.Thread(
                            target=self._run, daemon=True, name="tgpipe"
                        ).start()

                    def write(self, data):
                        self._pending += 1
                        self._q.put(data)

                    def _run(self):
                        while True:
                            data = self._q.get()
                            if data is None:
                                break
                            try:
                                self.h.wfile.write(data)
                                self.h.wfile.flush()
                                if cf is not None:
                                    cf.write(data)
                            except Exception:
                                pass
                            finally:
                                self._pending -= 1

                    def drain(self, timeout=60):
                        """有界等在途 chunk 写完再收工；超时放弃（连接已死，余块无意义）。"""
                        deadline = _time.time() + timeout
                        while self._pending > 0 and _time.time() < deadline:
                            _time.sleep(0.05)
                        try:
                            self._q.put(None)
                        except Exception:
                            pass

                pipe = _Pipe(self)

                try:
                    call(_stream_parallel_head(client, msg, pipe), timeout=900)
                    # 等 chunk 全部落完（含写盘）再关 .part 转正，防截断缓存：
                    # 长度与远端 size 不符（中途断开/排空超时）则丢弃 .part，不转正坏缓存
                    pipe.drain(60)
                    cf.close()
                    if not size or os.path.getsize(part_path) == int(size):
                        os.replace(part_path, cache_path)
                        with open(meta_path, "w", encoding="utf-8") as f:
                            json.dump({"size": os.path.getsize(cache_path), "mime": mime}, f)
                        try:
                            _evict_streams_to_cap()
                        except Exception:
                            pass
                        _signal_stream_fill(f"{cid}_{mid}", True)
                    else:
                        try:
                            os.remove(part_path)
                        except OSError:
                            pass
                except Exception as _exc:
                    import traceback
                    print("[stream] %s_%s failed %s: %s\n%s" % (cid, mid, type(_exc).__name__, _exc,
                          traceback.format_exc()), flush=True)
                    _signal_stream_fill(f"{cid}_{mid}", False)
                    try:
                        pipe.drain(0)
                    except Exception:
                        pass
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
                with _TASKS_LOCK:
                    done_paths = [
                        os.path.realpath(t.get("path") or "")
                        for t in TASKS.values()
                        if t.get("status") == "done" and t.get("path")
                    ]
                # 前缀要带边界：兄弟目录同前缀（CACHE+"x"）不能过
                allowed = (
                    p == CACHE_REAL
                    or p.startswith(CACHE_REAL + os.sep)
                    or p in done_paths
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
        # 整个主体包 try/except：非法 JSON/缺键/非 int → JSON 500，别连接重置
        try:
            self._do_post_body()
        except Exception as exc:
            try:
                self._send({"error": f"{type(exc).__name__}: {exc}"[:300]}, 500)
            except Exception:
                pass

    def _do_post_body(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        if u.path == "/bulkstats":
            titles = body.get("titles") or []
            chats = {}
            for t in titles[:80]:
                chats[t] = _bulk_folder_stats(t) if t else None
            self._send({"chats": chats})
        elif u.path == "/banned":
            cid = int(body.get("chat") or 0)
            on = bool(body.get("banned", True))
            with _BANNED_LOCK:
                s = set()
                try:
                    with open(BANNED_JSON, encoding="utf-8") as f:
                        s = {int(x) for x in json.load(f)}
                except Exception:
                    pass
                if on:
                    s.add(cid)
                else:
                    s.discard(cid)
                with open(BANNED_JSON, "w", encoding="utf-8") as f:
                    json.dump(sorted(s), f)
            self._send({"ok": True, "banned": sorted(s)})
        elif u.path == "/queue":
            action = body.get("action") or ""
            qid = body.get("id")
            if action == "add":
                _queue_add(body.get("cid"), body.get("topic"), body.get("title"))
            elif action == "remove":
                _queue_item_action(qid, "remove")
            elif action == "cancel":
                _queue_item_action(qid, "cancel")
            elif action == "retry":
                _queue_item_action(qid, "retry")
            elif action == "rescan":
                _queue_item_action(qid, "rescan")
            elif action == "video_min":
                _queue_set_video_min(body.get("value", 600))
            elif action == "reorder":
                _queue_reorder(body.get("order") or [])
            elif action == "pause":
                _queue_pause()
            elif action == "stop":
                _queue_stop()
            elif action == "start":
                _queue_set_state("running")
            elif action == "clear_done":
                _queue_clear_done()
            elif action == "scan":
                def _scan_bg():
                    try:
                        _queue_scan_videos()
                    except Exception as exc:
                        _wlog("[q] scan exc %s" % type(exc).__name__)
                threading.Thread(target=_scan_bg, daemon=True).start()
            self._send(_queue_snapshot())
        elif u.path == "/cachecheck":
            title = body.get("title") or ""
            ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
            root = os.path.join(BULK_ROOT, _bulk_sanitize(title, 60))
            mids = _manifest_mids(root)
            # 文件名兜底：新缓存队列不写 manifest，按落盘命名补全
            for dirpath, _dn, fnames in os.walk(root):
                for fn in fnames:
                    m = re.match(r"^(\d+)_", fn)
                    if m:
                        try:
                            mids.add(int(m.group(1)))
                        except ValueError:
                            pass
            self._send({"cached": [i for i in ids if i in mids]})
        elif u.path == "/__dbg":
            _dbg_append(body)
            self._send({"ok": True})
            return
        # 按需取 client：/cache/*、/play 等纯本地端点不被迫连 Telegram
        client = None
        if u.path == "/download":
            client = get_client()
            cid, mid = int(body["chat"]), int(body["id"])
            out = body.get("out")
            key = f"{cid}_{mid}"
            existing = TASKS.get(key)
            if existing:
                st = existing.get("status")
                if st == "done" and os.path.exists(existing.get("path") or ""):
                    _ok, _reason = _verify_media(existing["path"])
                    if _ok:
                        self._send({"task": existing})
                        return
                    # 残件被标了 done：删掉走重下，别短路
                    try:
                        os.remove(existing["path"])
                    except OSError:
                        pass
                if st in ("queued", "downloading"):
                    self._send({"task": existing})
                    return
            msg = call(_fetch_msg(client, cid, mid, body.get("topic")), 20)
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
                    # document 文件名可为 ..\..\evil 或绝对路径：消毒后再入库
                    name = _safe_name(nm, f"{key}.mp4")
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
            dur, w, h, title = _dl_meta_of(msg)
            t["duration"] = dur
            t["w"] = w
            t["h"] = h
            t["title"] = title
            t["topic"], t["topic_title"] = (
                (int(body["topic"]), "") if body.get("topic") else _dl_topic_of(cid, mid))
            TASKS[key] = t
            _save_tasks()
            _q.put(key)
            self._send({"task": t})
        elif u.path == "/downloads/delete":
            # 删任务记录 + 文件移入回收站(不硬删,删错了能捞回来)
            tid = body.get("id")
            with _TASKS_LOCK:
                t = TASKS.pop(tid, None)
            if t is None:
                self._send({"error": "no such task"}, 404)
                return
            p = t.get("path") or ""
            moved = ""
            if p and os.path.exists(p):
                trash = os.path.join(CACHE, "trash")
                os.makedirs(trash, exist_ok=True)
                base = os.path.basename(p)
                dst = os.path.join(trash, base)
                if os.path.exists(dst):
                    dst = os.path.join(trash, "%d_%s" % (int(_time.time()), base))
                try:
                    os.replace(p, dst)
                    moved = dst
                except OSError:
                    pass
            _save_tasks()
            self._send({"ok": True, "moved": moved})
        elif u.path == "/cached/delete":
            p = os.path.realpath(body.get("path") or "")
            if not p or not p.startswith(CACHE_REAL + os.sep) or not os.path.isfile(p):
                self._send({"error": "invalid path"}, 400)
                return
            trash = os.path.join(CACHE, "trash")
            os.makedirs(trash, exist_ok=True)
            dst = os.path.join(trash, os.path.basename(p))
            if os.path.exists(dst):
                dst = os.path.join(trash, "%d_%s" % (int(_time.time()), os.path.basename(p)))
            try:
                os.replace(p, dst)
            except OSError:
                pass
            _BULK_INDEX_MEM["t"] = 0.0
            _BULK_INDEX_MEM["map"] = {}
            self._send({"ok": True, "moved": dst})
        elif u.path == "/cache/scope":
            ids = body.get("ids")
            if not isinstance(ids, list):
                self._send({"error": "ids list required"}, 400)
                return
            titles = body.get("titles") if isinstance(body.get("titles"), dict) else None
            doc = _scope_save([str(i) for i in ids], titles)
            self._send({"ok": True, "ids": doc["ids"], "ts": doc["ts"]})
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
            client = get_client()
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
                # 原子检查+登记：running/已排队就不重复起 job，回当前状态
                _maybe_pfvid(cid)
            self._send({"ok": True, "state": _pfv_state(cid) if cid else None})
        elif u.path == "/prefetch/vip":
            _vip_prefetch_chain()
            self._send({"ok": True, "running": _VIP_CHAIN_RUNNING[0], "chats": VIP_CHAT_IDS})
        elif u.path == "/prefetch/groups":
            self._send({"ok": True, "started": _start_group_prefetch(body.get("titles") or [])})
        elif u.path == "/prefetch/stop":
            chat = body.get("chat")
            if chat:
                # 按频道停：只掐这个频道的预抓 job，别家照跑；游标已落盘，下次可续
                with _PQ_LOCK:
                    _PF_STOP_CH.add(int(chat))
                self._send({"ok": True, "per_channel": True, "chat": int(chat)})
            else:
                _PF_STOP[0] = True
                self._send({"ok": True})
        elif u.path == "/prefetch/day-start":
            if os.path.exists(_DAY_STOP_PATH):
                self._send({"ok": True, "skipped": "manual-stop"})
                return
            self._send({"ok": True, "skipped": False,
                        "started": _start_group_prefetch(body.get("titles") or ["大大", "VIP", "乱乱"])})
        elif u.path == "/prefetch/day-stop":
            _PF_STOP[0] = True
            try:
                with open(_DAY_STOP_PATH, "w", encoding="utf-8") as f:
                    json.dump({"at": _time.time()}, f)
            except OSError:
                pass
            self._send({"ok": True, "manual_stop": True})
        elif u.path == "/prefetch/day-resume":
            try:
                os.remove(_DAY_STOP_PATH)
            except OSError:
                pass
            self._send({"ok": True, "started": _start_group_prefetch(body.get("titles") or ["大大", "VIP", "乱乱"])})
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
                elif (bp := _bulk_lookup(chat, mid)):
                    target, kind = bp, "file"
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
            _child = subprocess.Popen([vlc, target], close_fds=True)
            threading.Thread(target=_raise_window_for_pid, args=(_child.pid,), daemon=True).start()
            self._send({"ok": True, "player": vlc, "kind": kind, "target": target})
        else:
            self._send({"error": "unknown endpoint"}, 404)


if __name__ == "__main__":
    # 单实例互斥：先独占探测端口，已有人监听就直接退出。
    # 2026-12-26 事故：三个实例共用同一个 Telegram 会话，互相把连接搞挂触发 429。
    # 探测 socket 不设 SO_REUSEADDR，Windows 上端口被占才会真正报 EADDRINUSE。
    _probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _probe.bind(("127.0.0.1", PORT))
    except OSError:
        print(f"[tgview] another instance already listening on 127.0.0.1:{PORT}, exiting", flush=True)
        sys.exit(1)
    finally:
        _probe.close()

    try:
        get_client()
    except Exception as exc:
        # Telegram 一时不稳别把整个服务死在启动期:HTTP 先起来,请求按需重试连接
        print("[tgview] startup connect deferred: %r" % (exc,), flush=True)
    # 批量缓存自动续跑已停用：缓存改为浏览时顺手落盘（2026-12-26 阿垚决策）
    class _SingleInstanceHTTPServer(ThreadingHTTPServer):
        # 关掉 SO_REUSEADDR（HTTPServer 默认开）：否则 Windows 上
        # 第二个实例能"偷走"已占用的端口，和上面的探测一起构成互斥。
        allow_reuse_address = 0

    srv = _SingleInstanceHTTPServer(("127.0.0.1", PORT), Handler)
    print("tgview_api listening on 127.0.0.1:%d pid=%d cache=%s" % (PORT, os.getpid(), CACHE_REAL), flush=True)
    # 缓存队列：绑定成功（= 我是唯一监听者）才加载状态 + 起调度线程；
    # 看门狗在重启缝隙里抢启的实例会在这之前 bind 失败退出，不会双跑调度
    _queue_load()
    _pf_load_state()
    threading.Thread(target=_queue_scheduler_loop, daemon=True).start()
    srv.serve_forever()
