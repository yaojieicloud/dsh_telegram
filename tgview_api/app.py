"""tgview_api.app — DSH Telegram 复刻插件的 host 侧服务（FastAPI，REQ-7-1-7）。

复用 tg-download 的登录态（session.txt）与系统代理探测，暴露 JSON 接口给 client.js：
  GET /filters /dialogs /channel /messages /media /topics /thread /linkpost /avatar /thumb /stream /file …
  POST /download /queue /prefetch* /cache* /banned /play …
契约冻结：路径/参数/返回体形状不变；additive 仅响应头 X-Tgview-Stale: 1（浏览查新失败回落本地镜像）
与 /queue 新增字段 roads / watchdog / cache_stopped。纯读 + 下载，不含发送/回复/编辑/转发。绑定 127.0.0.1。
连接：roads.ConnectionFactory 唯一造连（imgtxt / video / browse 三路），本模块不直接建连。
"""
import asyncio
import collections
import logging
import logging.handlers
import hashlib
import json
import os
import re
import subprocess
import sys
import threading

# Windows：spawn 控制台程序（ffprobe/ffmpeg）时不弹新控制台窗口；非 Windows 为 0（无害）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 看门狗拉起的进程 stdout 是 gbk：频道名带 emoji 会炸 print（_bulk_run 曾因此 FATAL）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    GetRepliesRequest,
    GetDiscussionMessageRequest,
    GetForumTopicsRequest,
)
from telethon.tl.functions.channels import GetFullChannelRequest

# 执行核心（REQ-1 重造）：同目录模块；脚本方式运行时 sys.path 含本目录
from executor import QueueExecutor, download_media_unified, _sniff_ext
import config

# 常量单源（REQ-7-1-1）：端口 / 路径 / 冻结限额全部从 config 读取，本文件不再散落定义
from config import (PORT, SKILL_SESSION, CACHE, CACHE_REAL, VIDEO_PARTS,
                    WATCHDOG_STATE_JSON)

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
# 容器有界（REQ-7-1-9）：超过 DL_LOCKS_CAP 时淘汰最旧的空闲锁，正在持有的锁不淘汰
_DL_LOCKS = {}
_DL_LOCKS_GATE = threading.Lock()


def _dl_lock_for(path):
    with _DL_LOCKS_GATE:
        lk = _DL_LOCKS.get(path)
        if lk is None:
            if len(_DL_LOCKS) >= config.DL_LOCKS_CAP:
                for k in [k for k, v in _DL_LOCKS.items() if not v.locked()][:len(_DL_LOCKS) - config.DL_LOCKS_CAP + 1]:
                    _DL_LOCKS.pop(k, None)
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
            _SCOPE_MEM["filters"] = _browse_call(lambda c: c(GetDialogFiltersRequest()), timeout=30, label="filters")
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
import queue as _queue   # 兼容旧引用（_Pipe 已迁 FastAPI 段）
import time as _time

TASKS = {}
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
                        _download_enqueue(t["id"])
                    TASKS[t["id"]] = t
        except Exception as exc:
            print(f"[tgview] _load_tasks failed: {type(exc).__name__}: {exc}", flush=True)


# ---------------- 三路连接框架（REQ-7-1-2）：全库唯一造连处在 roads.ConnectionFactory ----------------
# 旧 5 worker 池 / get_client 断线重建 / _PREFETCH、_PF_PENDING 杂工管道已解散（D4）：
# 预抓与手动下载任务直接进对应路的队列，HTTP 层按路派发。
from roads import RoadManager, RoadProxy, detect_proxy, set_halt_hook  # noqa: E402

ROADS = RoadManager()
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
            res = _browse_call(lambda c: c(GetRepliesRequest(peer=PeerChannel(cid), msg_id=tv, **kw2)),
                               timeout=60, label="oldest-%s-%s" % (cid, tv))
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
        if _chat_in_scope(None, cid):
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


_BULK_INDEX_MEM = {"t": 0.0, "map": {}, "dir_keys": {}}
_BULK_DIR_MTIMES = {}                 # 目录 mtime 快照：增量刷新只重扫变化过的目录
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


def _bulk_scan_dir(dirpath, fnames, title_cid, out):
    """单个 bulk 目录入索引（manifest 链接 + 文件名兜底），返回本目录贡献的 key 集合。"""
    keys = set()
    rel = os.path.relpath(dirpath, BULK_ROOT)
    chan = rel.split(os.sep)[0] if rel and rel != "." else ""
    cid = title_cid.get(chan)
    if "manifest.json" in fnames:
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
                    k = (int(m.group(1)), int(m.group(2)))
                    out[k] = p
                    keys.add(k)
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
            keys.add(key)
    return keys


def _bulk_index_build():
    """全量重建 bulk 索引（首启 / 索引被清空时）。请求路径绝不现算：
    请求线程同步 walk+getsize 19k 文件会被饿 10 多秒（实测首条 17s、次条 0.01s）。"""
    out = {}
    dir_keys = {}
    title_cid = _title_cid_map()
    global _TITLE_CID_MEM
    _TITLE_CID_MEM = dict(title_cid)
    if os.path.isdir(BULK_ROOT):
        for dirpath, _dirnames, fnames in os.walk(BULK_ROOT):
            ks = _bulk_scan_dir(dirpath, fnames, title_cid, out)
            dir_keys[dirpath] = ks
            try:
                _BULK_DIR_MTIMES[dirpath] = os.stat(dirpath).st_mtime
            except OSError:
                pass
    with _BULK_INDEX_LOCK:
        _BULK_INDEX_MEM["t"] = _time.time()
        _BULK_INDEX_MEM["map"] = out
        _BULK_INDEX_MEM["dir_keys"] = dir_keys


def _bulk_index_incremental():
    """增量刷新（REQ-7-1-9，替代 60s 全量 walk）：只重扫 mtime 变化过的目录，
    未变化目录不 getsize；目录被删则移除其条目。索引为空（首启/被清）时退化为全量。"""
    with _BULK_INDEX_LOCK:
        cur = dict(_BULK_INDEX_MEM["map"])
        dir_keys = {k: set(v) for k, v in (_BULK_INDEX_MEM.get("dir_keys") or {}).items()}
    if not cur and os.path.isdir(BULK_ROOT) and any(os.scandir(BULK_ROOT)):
        _bulk_index_build()
        return "full"
    title_cid = dict(_TITLE_CID_MEM or _title_cid_map())
    changed = False
    seen = set()
    if os.path.isdir(BULK_ROOT):
        for dirpath, _dirnames, fnames in os.walk(BULK_ROOT):
            seen.add(dirpath)
            try:
                mt = os.stat(dirpath).st_mtime
            except OSError:
                continue
            if _BULK_DIR_MTIMES.get(dirpath) == mt:
                continue
            # 目录变了：先撤掉旧条目再重扫
            for k in dir_keys.get(dirpath, ()):
                cur.pop(k, None)
            dir_keys[dirpath] = _bulk_scan_dir(dirpath, fnames, title_cid, cur)
            _BULK_DIR_MTIMES[dirpath] = mt
            changed = True
    for gone in [d for d in dir_keys if d not in seen]:
        for k in dir_keys.pop(gone, ()):
            cur.pop(k, None)
        _BULK_DIR_MTIMES.pop(gone, None)
        changed = True
    if changed:
        with _BULK_INDEX_LOCK:
            _BULK_INDEX_MEM["t"] = _time.time()
            _BULK_INDEX_MEM["map"] = cur
            _BULK_INDEX_MEM["dir_keys"] = dir_keys
    return "incremental" if changed else "unchanged"


def _bulk_index_refresh_loop():
    _bulk_index_build()
    while True:
        _time.sleep(60)
        try:
            _bulk_index_incremental()
        except Exception:
            pass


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
                timeout=30, capture_output=True, creationflags=_NO_WINDOW)
            if r.returncode == 0 and os.path.exists(poster) and os.path.getsize(poster) > 0:
                return poster
        except Exception:
            pass
    return None


_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".wmv", ".ogv", ".3gp")


# ---------------- 缓存队列状态文件（执行核心在 executor.py，REQ-1 重造） ----------------
QUEUE_JSON = os.path.join(CACHE, "queue.json")
_VERIFY_REPORT = os.path.join(CACHE, "verify-report.json")
DL_DIR_SAFE = r"C:\Users\Yaojie\Downloads"
# 预抓路径沿用的增量重叠窗口（条）；队列路径已改用 executor.OVERLAP（P3 收编时统一）
_Q_OVERLAP = 200


def _dl_name_ok(fn):
    """tgview 落盘命名：{cid}_{mid}.* 或 {mid}_{标题}.*；裸数字名不算（误删教训）"""
    return bool(re.match(r"^\d+_\w", fn)) or bool(re.match(r"^\d+_\d+\.", fn))


_CACHE_FP = [0.0, 0.0]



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
    """返回 (ok, reason)。视频走 ffprobe；图片只查非空。
    测试接缝：TGVIEW_VERIFY=lenient 跳过 ffprobe（E2E/soak 假视频是零字节，只验转正逻辑）。"""
    if os.environ.get("TGVIEW_VERIFY") == "lenient":
        return (os.path.exists(path) and os.path.getsize(path) > 0), "empty"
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
                            "-of", "json", path], capture_output=True, timeout=25,
                           creationflags=_NO_WINDOW)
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
                    _maybe_prefetch(None, cid, force=True)
                except Exception:
                    pass
                _maybe_pfvid(cid)
                while True:
                    with _PF_LOCK:
                        done = cid not in _PF_RUNNING and (_PFV.get(cid) or {}).get("state") != "running"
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
            client = None
            i = 0
            inflight = []
            while i < len(ordered_cids):
                if _PF_STOP[0]:
                    break
                while len(inflight) >= 2 and not _PF_STOP[0]:
                    with _PF_LOCK:
                        inflight = [c for c in inflight if c in _PF_RUNNING or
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
    filters = _client_filters(None) or []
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
_PF_LOCK = threading.RLock()      # 预抓运行态锁（原 _PQ_LOCK）
_PF_RUNNING = set()               # 图片预抓运行中的频道（原 _PREFETCH 运行态；进度以持久化记录为准）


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


def _pf_call(make_coro, timeout=120):
    """预抓 RPC 经图片文本路队列执行（串行 / 受 stop 门控 / 计 429）；make_coro(client) → 协程。"""
    fut = ROADS.submit("imgtxt", lambda c: make_coro(c), bg=True, timeout=timeout)
    return fut.result(timeout + 5)


def _pf_latest_id(cid):
    """频道当前最新消息 ID：1 次 RPC；拿不到返回 None。"""
    try:
        ms = list(_pf_call(lambda c: c.get_messages(PeerChannel(cid), limit=1), 60) or [])
        return max((int(m.id) for m in ms), default=None)
    except Exception:
        return None


def _pf_state(cid):
    """面板可见状态：持久化记录为准（逐页落盘，重启后也看得见）；运行中给 running。"""
    rec = _pf_rec(cid)
    if rec:
        out = {"state": rec.get("state") or "none",
               "msgs": rec.get("msgs") or 0, "imgs": rec.get("imgs") or 0,
               "imgsDone": rec.get("imgsDone") or 0,
               "head": rec.get("head"), "cursor": rec.get("cursor"), "persisted": True}
        if rec.get("doneTs"):
            out["doneTs"] = rec["doneTs"]
        with _PF_LOCK:
            if cid in _PF_RUNNING:
                out["state"] = "running"
        return out
    with _PF_LOCK:
        if cid in _PF_RUNNING:
            return {"state": "running", "msgs": 0, "imgs": 0, "imgsDone": 0}
    return None


def _pf_update(cid, **kw):
    """图片预抓进度：直接落持久化记录（逐页写盘 = 断点续跑依据）。"""
    _pf_persist(cid, **kw)
    return _pf_rec(cid)


def _maybe_prefetch(client, cid, force=False):
    """范围内频道打开后自动预抓（文字+图片），6 小时内不重复。扫描线程不握连接：
    每页 RPC 经图片文本路队列（_pf_call），媒体入对应路队列。"""
    with _PF_LOCK:
        if cid in _PF_RUNNING:
            return
        if not force:
            mir = _mirror_load(cid)
            last = float(mir.get("_pf_ts") or 0)
            if _time.time() - last < 6 * 3600:
                return
        _PF_RUNNING.add(cid)
        _pf_persist(cid, state="running", msgs=0, imgs=0, imgsDone=0)
    threading.Thread(target=_pf_job, args=(cid,), daemon=True).start()


def _maybe_pfvid(cid):
    """视频预抓入口：running 中就不重复起 job（原子检查+登记）。"""
    with _PF_LOCK:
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
    del cl  # 参数保留兼容旧签名；RPC 一律经图片文本路队列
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
                msgs = list(_pf_call(lambda c: c.get_messages(PeerChannel(cid), **kw), 120) or [])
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
        vids = []
        for m in msgs:
            if floor is not None and m.id < floor:
                continue  # 增量窗口外：已缓存且不在重叠区
            media = getattr(m, "media", None)
            mk = type(media).__name__ if media is not None else ""
            is_img = mk == "MessageMediaPhoto"
            is_vid = mk == "MessageMediaVideo" or (
                mk == "MessageMediaDocument"
                and (getattr(media.document, "mime_type", "") or "").startswith("video/"))
            if kind == "img":
                # 图片文本路扫描：图片自己下；发现视频只登记进视频路队列，不顺手下（REQ-7-1-4）
                if is_vid and not _media_existing(cid, m.id):
                    vids.append(m.id)
                hit = is_img
            else:
                hit = is_vid
            if hit and not _media_existing(cid, m.id):
                page.append(m.id)
        acc["media"] += len(page)
        upd(cid, msgs=acc["msgs"], **{media_key: acc["media"]})
        for mid in page:
            _pf_enqueue_media(cid, mid, "pfimg" if kind == "img" else "pfvid")
        for mid in vids:
            _pf_register_video(cid, mid)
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
    rec = _pf_rec(cid)
    cursor = rec.get(pfx + "cursor")
    head = rec.get(pfx + "head")
    scan_at = rec.get(pfx + "scan_at")
    acc = {"msgs": 0, "media": 0}
    stopped = False
    new_head = head
    if head is not None:
        # 增量：1 次 RPC 看有没有新消息，没有就直接完事
        latest = _pf_latest_id(cid)
        if latest is not None and latest <= head:
            upd(cid, state="done", doneTs=_time.time())
            _pf_persist(cid, **{(pfx + "state") if pfx else "state": "done",
                                (pfx + "doneTs") if pfx else "doneTs": _time.time()})
            return
        max_id, stopped = _pf_walk(cid, None, kind, None, head - _Q_OVERLAP + 1, acc=acc, upd=upd, pfx=pfx)
        if max_id:
            new_head = max(max_id, head)
    elif cursor is not None:
        # 续扫：先补 scan_at 之后的新增（如果记过），再从游标往旧接着翻
        max_id = None
        if scan_at is not None:
            latest = _pf_latest_id(cid)
            if latest is not None and latest > scan_at:
                max_id, stopped = _pf_walk(cid, None, kind, None, scan_at - _Q_OVERLAP + 1, acc=acc, upd=upd, pfx=pfx)
                if stopped:
                    upd(cid, state="stopped")
                    _pf_persist(cid, **{(pfx + "state") if pfx else "state": "stopped"})
                    return
                if max_id:
                    # 补完这段新增：scan_at 推到这，下次续扫不用再重补
                    _pf_persist(cid, **{pfx + "scan_at": max_id})
        m2, stopped = _pf_walk(cid, None, kind, cursor, None, acc=acc, upd=upd, pfx=pfx)
        best = max(x for x in (max_id, m2) if x) if (max_id or m2) else None
        if best:
            new_head = best
    else:
        # 全量（首次）
        max_id, stopped = _pf_walk(cid, None, kind, None, None, record_scan_at=True, acc=acc, upd=upd, pfx=pfx)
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
    if not _PF_SEM.acquire(timeout=600):
        # 安全网（REQ-1-1-6）：4 路被占满 600s（通常是挂死 job）→ 不再永久阻塞，
        # 标状态返回，面板不显幽灵 running（_maybe_prefetch 预登记了 running）
        _pf_update(cid, state="stopped", message="预抓队列满（4 路在跑），稍后再试")
        _pf_persist(cid, state="stopped", message="预抓队列满（4 路在跑），稍后再试")
        return
    try:
        _pf_run(cid, "img", _pf_update, "", "imgs")
    except Exception as exc:
        _pf_update(cid, state="error", message=f"{type(exc).__name__}: {exc}"[:200])
        _pf_persist(cid, state="error", message=("%s: %s" % (type(exc).__name__, exc))[:200])
    finally:
        _PF_STOP_CH.discard(cid)
        with _PF_LOCK:
            _PF_RUNNING.discard(cid)
        _PF_SEM.release()


_PFV = {}


def _pfv_state(cid):
    """面板可见状态：running 给实时；否则回落持久化记录（vid_ 前缀字段）。"""
    with _PF_LOCK:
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
    with _PF_LOCK:
        st = _PFV.setdefault(
            cid, {"state": "running", "msgs": 0, "vids": 0, "vidsDone": 0, "started": _time.time()}
        )
        st.update(kw)
        return dict(st)


def _pfjob_videos(cid):
    """整群视频预抓：翻全量消息，视频消息入并行队列落缓存。水位/游标见 _pf_run。"""
    if not _PF_SEM.acquire(timeout=600):
        # 安全网（REQ-1-1-6）：4 路被占满 600s（通常是挂死 job）→ 不再永久阻塞，
        # 标状态返回，面板不显幽灵 running（_maybe_pfvid 预登记了 running）
        _pfv_update(cid, state="stopped", message="预抓队列满（4 路在跑），稍后再试")
        _pf_persist(cid, vid_state="stopped", message="预抓队列满（4 路在跑），稍后再试")
        return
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
# 容器有界（REQ-7-1-9）：超过 SKIP_CAP 时按插入顺序淘汰最旧条目
_SKIP_ORDER = collections.deque()


def _skip_bounded():
    while len(_SKIP) > config.SKIP_CAP:
        old = _SKIP_ORDER.popleft() if _SKIP_ORDER else next(iter(_SKIP))
        _SKIP.pop(old, None)


def _skip_note(key, kind):
    _e = _SKIP.get(key) or {}
    if key not in _SKIP:
        _SKIP_ORDER.append(key)
    _SKIP[key] = {"kind": kind, "tries": _e.get("tries", 0) + 1}
    _skip_bounded()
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
        path = await client.download_media(msg, file=target, progress_callback=progress_callback)
        if not path:
            raise IOError("下载无产物（消息无媒体或类型不支持）")
        return path
    doc = media.document
    size = int(getattr(doc, "size", 0) or 0)
    part_size = 256 * 1024
    if size < part_size * 2 or not size:
        path = await client.download_media(msg, file=target, progress_callback=progress_callback)
        if not path:
            raise IOError("下载无产物（消息无媒体或类型不支持）")
        return path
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
        # stride 方案：lane idx 负责分片 idx、idx+nparts、idx+2*nparts…
        # 第 k 片的文件位置 = (idx + k*nparts)*part_size —— 与 _stream_parallel_head 对齐；
        # 不能按连续偏移写（那样分片互相覆盖、整文件打乱，ffprobe 完验必炸）
        k = 0
        try:
            async for chunk in client._iter_download(
                    location, offset=idx * part_size, stride=part_size * nparts,
                    chunk_size=part_size, request_size=part_size,
                    file_size=size, msg_data=msg_data):
                async with write_lock:
                    f.seek((idx + k * nparts) * part_size)
                    f.write(chunk)
                    k += 1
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
    except BaseException:
        # 含 CancelledError（插队硬砍 / 停机）：先关句柄再删残件，Windows 上否则删不掉；
        # 未完成文件不转正
        f.close()
        try:
            os.remove(target)
        except OSError:
            pass
        raise
    f.close()
    return target


async def _download_video_cached(cl, msg, base, verify, progress_callback=None):
    """视频缓存下载标准（REQ-7-1-5）：分片 VIDEO_PARTS 并行写 {base}.part → 体量校验 → 完验 →
    原子转正 {base}{ext}；失败/被砍删残件、不转正。base 不带扩展名（与 _media_existing 命名一致）。"""
    part = base + ".part"
    size = _msg_size(msg) or 0
    await _download_parallel(cl, msg, part, progress_callback=progress_callback, parts=VIDEO_PARTS)
    # 非 document 媒体回退 download_media 时 telethon 会给 .part 自动补扩展名：按候选族定位实际文件
    actual = next((p for p in _candidate_paths(part) if os.path.getsize(p) > 0), None)
    if not actual:
        _remove_cached_part(base)
        raise IOError("下载无产物")
    if size and os.path.getsize(actual) != int(size):
        _remove_cached_part(base)
        raise IOError(f"size mismatch: {os.path.getsize(actual)} != {size}")
    ext = _sniff_ext(actual) or ""
    if ext not in _VIDEO_EXTS:
        ext = os.path.splitext(actual)[1].lower()
    if ext not in _VIDEO_EXTS:
        ext = ".mp4"
    ok, reason = verify(actual)
    if not ok:
        _remove_cached_part(base)
        raise IOError("完整性校验失败: %s" % reason)
    target = base + ext
    os.replace(actual, target)
    _remove_cached_part(base)
    return target


async def _queue_video_downloader(client, msg, base, verify, on_progress):
    """drain 视频 lane 的分片并行下载适配：复用 _download_video_cached 标准（跟手动下载/在线播放
    一条路，缓存视频与下载视频归一）。on_progress 刷心跳——_download_video_cached 的
    progress_callback(written, size) 取 written 回调给执行器心跳。"""
    return await _download_video_cached(client, msg, base, verify,
                                        progress_callback=lambda w, _s: on_progress(w))


def _remove_cached_part(base):
    """硬砍/失败清残件：.part 及并行引擎可能落的同名族，不转正。"""
    for ext in _MEDIA_EXTS:
        q = base + ".part" + ext
        try:
            if os.path.exists(q):
                os.remove(q)
        except OSError:
            pass


async def _fetch_media_to_cache(cl, cid, mid, topic):
    """/media 在线路径：取消息 → 落 CACHE 规范名 {cid}_{mid}（telethon 补扩展名，_media_existing 兼容）。"""
    msg = await asyncio.wait_for(_fetch_msg(cl, cid, mid, topic), 90)
    path = await cl.download_media(msg, file=os.path.join(CACHE, f"{cid}_{mid}"))
    if not path:
        raise IOError("下载无产物")
    return path


def _stream_online(cid, mid, topic, pipe, timeout=900, msg=None):
    """在线播放取块走视频路（REQ-7-1-5）：队首、bg=False（手动行为，不受 /queue stop 影响、不被插队砍）。
    msg 已取到就直接用（省一次 RPC）；阻塞等整段流结束，失败抛异常由调用方清 .part。"""
    async def job(cl):
        m = msg or await asyncio.wait_for(_fetch_msg(cl, cid, mid, topic), 90)
        if m is None:
            raise IOError("消息取不到")
        await _stream_parallel_head(cl, m, pipe, parts_n=VIDEO_PARTS)
        return m

    return ROADS.submit("video", job, timeout=timeout, bg=False, front=True,
                        label="stream-%s-%s" % (cid, mid)).result(timeout + 30)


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


# ---- 路队列 job（原 _worker_main 的两个分支，改为跑在各自路的 loop 上） ----
async def _job_pf_media(cl, cid, mid, kind):
    """预抓单媒体：pfimg=图片文本路（统一执行器单路）；pfvid=视频路（单文件分片 VIDEO_PARTS 并行
    写 .part → 体量校验 → 完验 → 原子转正，失败删残件不转正）。"""
    p = os.path.join(CACHE, f"{cid}_{mid}")
    sk = (cid, mid)
    if _SKIP.get(sk, {}).get("tries", 0) >= 3:
        return
    if kind == "pfvid" and _time.time() < _VPAUSE["until"]:
        return
    _wlog(f"start {kind} {cid}_{mid}")
    ok = True
    try:
        if not _media_existing(cid, mid):
            _wlog(f"  getmsg {cid}_{mid}")
            msg = await asyncio.wait_for(cl.get_messages(PeerChannel(cid), ids=mid), 90)
            if msg is None:
                raise IOError("消息取不到")
            if kind == "pfvid":
                await _download_video_cached(cl, msg, p, _verify_media)
            else:
                await download_media_unified(
                    cl, msg, p, verify=_verify_media, idle_timeout=120.0, poll=2.0)
    except TimeoutError as exc:
        _wlog(f"  idle-skip {kind} {cid}_{mid}: {exc}"[:120])
        _e = _SKIP.get(sk) or {}
        _skip_note(sk, kind)
        if kind == "pfvid":
            _VPAUSE["fails"] += 1
            if _VPAUSE["fails"] >= 3:
                _VPAUSE["until"] = _time.time() + 600
                _VPAUSE["fails"] = 0
                _wlog("  video queue paused 600s (node throttling big transfers)")
        ok = False
    except Exception as exc:
        ok = False
        _wlog(f"  pf exc {cid}_{mid} {type(exc).__name__}: {exc}"[:120])
    if ok:
        _SKIP.pop(sk, None)
        _wlog(f"  done {kind} {cid}_{mid}")
        if kind == "pfvid":
            _VPAUSE["fails"] = 0
            st = _pfv_state(cid) or {}
            _pfv_update(cid, vidsDone=(st.get("vidsDone") or 0) + 1)
        else:
            st = _pf_state(cid) or {}
            _pf_update(cid, imgsDone=(st.get("imgsDone") or 0) + 1)
    else:
        _wlog(f"  fail {kind} {cid}_{mid}")


def _pf_enqueue_media(cid, mid, kind):
    """预抓媒体入对应路队列（bg=True：受 /queue stop 门控）；视频任务被插队硬砍时清 .part 不转正。"""
    road = "imgtxt" if kind == "pfimg" else "video"
    base = os.path.join(CACHE, f"{cid}_{mid}")

    async def job(cl):
        await _job_pf_media(cl, cid, mid, kind)
    ROADS.submit(road, job, bg=True, label="%s-%s-%s" % (kind, cid, mid),
                 on_cancel=(lambda: _remove_cached_part(base)) if kind == "pfvid" else None)


def _pf_register_video(cid, mid):
    """图片文本路扫描发现视频 → 登记进视频路队列（去重；下载由视频路按自己节奏做）。"""
    base = os.path.join(CACHE, f"{cid}_{mid}")

    async def job(cl):
        await _job_pf_media(cl, cid, mid, "pfvid")
    return ROADS.register_video(cid, mid, job, on_cancel=lambda: _remove_cached_part(base))


async def _job_download(cl, key):
    """手动下载任务（视频路，队首插队，bg=False 不受 /queue stop 影响）。"""
    with _TASKS_LOCK:
        task = dict(TASKS.get(key) or {})
    if not task:
        return
    with _TASKS_LOCK:
        task["status"] = "downloading"
        task["progress"] = 0
        TASKS[key].update(task)
    _save_tasks()
    try:
        msg = await asyncio.wait_for(
            _fetch_msg(cl, task["chat"], task["mid"], task.get("topic")), 90)
        if msg is None:
            raise IOError("消息取不到（mid=%s 不存在、无媒体或无权限）" % task["mid"])
        out = task.get("out") or CACHE
        os.makedirs(out, exist_ok=True)
        target = _safe_target(out, task["name"], f"{task['chat']}_{task['mid']}")

        def cb(cur, total, _k=key):
            with _TASKS_LOCK:
                _t = TASKS.get(_k)
                if _t is None:
                    return
                _t["done"] = cur
                _t["total"] = total
                _t["progress"] = (cur / total) if total else 0

        _size = _msg_size(msg) or 0
        _cap = min(2400, max(600, _size / 300000)) if _size else 600
        path = await asyncio.wait_for(
            _download_parallel(cl, msg, target, progress_callback=cb, parts=VIDEO_PARTS), _cap)
        _ok, _reason = _verify_media(path)
        if not _ok:
            _wlog(f"  verify-fail {key}: {_reason}")
            try:
                os.remove(path)
            except OSError:
                pass
            with _TASKS_LOCK:
                TASKS[key].update(status="error", message="完整性校验失败: %s" % _reason)
            return
        with _TASKS_LOCK:
            TASKS[key].update(status="done", path=path, size=os.path.getsize(path),
                              progress=1, message="")
    except Exception as exc:
        _wlog(f"  exc {key} {type(exc).__name__}: {exc}"[:160])
        with _TASKS_LOCK:
            if key in TASKS:
                TASKS[key].update(status="error", message=f"{type(exc).__name__}: {exc}"[:200])
    finally:
        _save_tasks()


def _download_enqueue(key):
    """手动下载入视频路队首（插队=硬砍在跑后台缓存任务）；本任务不会被别的手动任务砍。"""
    with _TASKS_LOCK:
        t = TASKS.get(key) or {}
        target = _safe_target(t.get("out") or CACHE, t.get("name") or key, key) if t else os.path.join(CACHE, key)

    async def job(cl):
        await _job_download(cl, key)
    ROADS.submit("video", job, bg=False, front=True, label="dl-" + key,
                 on_cancel=lambda: _remove_partial(target))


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


# ---------------- 三路挂接（REQ-7-1-2）+ 标记停设施（REQ-7-1-8） ----------------
# 旧 get_client 断线重建 / 共享 _loop 已删；连接由 roads.ConnectionFactory 唯一提供。


def _atomic_json(path, obj):
    """原子写小 JSON（tmp+replace），防半写撕坏。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def write_halt_reason(reason, wait_seconds):
    """halt_reason.json（schema 冻结 §3.3）：{reason, wait_seconds, ts}；reason ∈ rate_limit_429 | memory_limit。"""
    doc = {"reason": reason, "wait_seconds": int(wait_seconds or 0), "ts": _time.time()}
    _atomic_json(config.HALT_REASON_JSON, doc)
    return doc


def read_halt_reason():
    try:
        with open(config.HALT_REASON_JSON, encoding="utf-8-sig") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("reason") in ("rate_limit_429", "memory_limit"):
            return d
    except Exception:
        pass
    return None


def clear_halt_reason():
    """新进程启动即消费旧标记（看门狗在上次退出后已读过；旧文件不得误触发下一次分支）。"""
    try:
        os.remove(config.HALT_REASON_JSON)
    except OSError:
        pass


def write_pid():
    """server.pid：纯整数 PID 文本（无 JSON/空格），供看门狗验身。"""
    os.makedirs(config.CACHE, exist_ok=True)
    with open(config.PID_FILE, "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
    return os.getpid()


def remove_pid():
    try:
        os.remove(config.PID_FILE)
    except OSError:
        pass


def flush_progress():
    """标记停前进度落盘：队列状态（Journal 每次迁移已原子写，这里再强制存一次）+ 下载任务。"""
    try:
        EXECUTOR.journal._save()
    except Exception:
        pass
    try:
        _save_tasks()
    except Exception:
        pass


# 整服务标记停： roads.request_halt → 本钩子 → 写 halt_reason.json + 落盘 + 请 uvicorn 干净停；
# 退出码由 server.py 在 uvicorn 退出后按 pending 执行（进程自身不 exec/不自拉起）
HALT = {"pending": None, "reason": None, "shutdown": None, "notified": False}


def halt_hook(reason, wait_seconds):
    """整服务标记停钩子（429 连续 10 次 / 内存超限共用）。幂等：只处理第一次。"""
    if HALT["pending"] is not None:
        return HALT["pending"]
    code = config.EXIT_MEMORY_LIMIT if reason == "memory_limit" else config.EXIT_RATE_LIMIT_429
    HALT["pending"] = code
    HALT["reason"] = reason
    print("[tgview] HALT reason=%s wait_seconds=%s exit=%d" % (reason, wait_seconds, code), flush=True)
    try:
        write_halt_reason(reason, wait_seconds)
        flush_progress()
    except Exception as exc:
        print("[tgview] halt bookkeeping failed: %r" % (exc,), flush=True)
    fn = HALT["shutdown"]
    if fn is not None:
        try:
            fn()
        except Exception as exc:
            print("[tgview] shutdown request failed: %r" % (exc,), flush=True)
    return code


set_halt_hook(halt_hook)


# ---------------- 内存自保护（REQ-7-1-10） ----------------
def commit_bytes():
    """本进程 commit 字节数：Windows 取 GetProcessMemoryInfo.PagefileUsage（提交电荷，非工作集）；
    其他平台回退 psutil 私有字节；都拿不到返回 0（不误判）。"""
    try:
        import ctypes
        import ctypes.wintypes as _w

        class _PMC(ctypes.Structure):
            _fields_ = [("cb", _w.DWORD), ("PageFaultCount", _w.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return int(pmc.PagefileUsage)
    except Exception:
        pass
    try:
        import psutil
        return int(psutil.Process().memory_info().private or psutil.Process().memory_info().vms)
    except Exception:
        return 0


def memory_alert_text(limit_bytes):
    """内存标记停告警文案（中文；可见弹窗由宿主 index.js 在 exit 87 时发出，这里记日志 + 钩子）。"""
    return ("tgview 服务内存超过 %.1f GiB，已干净停（进度存盘、断点可续）。看门狗不会自动重启："
            "请在方便时重新启用插件，或点「重新启动服务」。" % (limit_bytes / 1024 ** 3))


class MemGuard(threading.Thread):
    """服务自盯 commit：每 interval 秒采样；超过 limit_bytes → 告警（alert 钩子）+ halt_hook("memory_limit", 0)
    （写 halt_reason.json + 进度落盘 + 请 uvicorn 干净停 → exit 87）。只触发一次；绝不 execv/自拉起。"""

    def __init__(self, limit_bytes=None, interval=None, measure=None, alert=None):
        super().__init__(daemon=True, name="tgv-memguard")
        self.limit_bytes = int(limit_bytes if limit_bytes is not None else config.MEM_COMMIT_LIMIT_BYTES)
        self.interval = float(interval if interval is not None else config.MEM_CHECK_INTERVAL_S)
        self.measure = measure or commit_bytes
        self.alert_fn = alert or (lambda msg: logging.getLogger("tgview.mem").error(msg))
        self.stop_event = threading.Event()
        self.samples = []
        self.triggered = 0
        self.last_alert = ""

    def stop(self):
        self.stop_event.set()

    def check_once(self):
        v = int(self.measure() or 0)
        self.samples.append(v)
        if v > self.limit_bytes:
            self.triggered += 1
            self.last_alert = memory_alert_text(self.limit_bytes)
            try:
                self.alert_fn(self.last_alert)
            except Exception:
                pass
            halt_hook("memory_limit", 0)
            return True
        return False

    def run(self):
        while not self.stop_event.is_set():
            try:
                if self.check_once():
                    return
            except Exception as exc:
                logging.getLogger("tgview.mem").warning("mem guard sample failed: %r", exc)
            self.stop_event.wait(self.interval)


MEM_GUARD = [None]


def start_mem_guard(**kw):
    """启动内存自监控（幂等）；server.py 在服务起来后调用。"""
    if MEM_GUARD[0] is None or not MEM_GUARD[0].is_alive():
        MEM_GUARD[0] = MemGuard(**kw)
        MEM_GUARD[0].start()
    return MEM_GUARD[0]


def stop_mem_guard():
    if MEM_GUARD[0] is not None:
        MEM_GUARD[0].stop()


# ---------------- 日志轮转（REQ-7-1-9） ----------------
def setup_logging():
    """Python 自管 RotatingFileHandler：LOG_FILE（缓存目录 server.log），maxBytes = LOG_MAX_MB×1024²，
    backupCount = LOG_BACKUP_COUNT（活动 + 3 备份）；stdout 照打（→ server-auto.log，由 index.js 拉起时切分）。"""
    root = logging.getLogger()
    if any(isinstance(h, logging.handlers.RotatingFileHandler) and getattr(h, "baseFilename", "") == os.path.abspath(config.LOG_FILE)
           for h in root.handlers):
        return None
    os.makedirs(config.LOG_DIR, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(config.LOG_FILE, maxBytes=config.LOG_MAX_BYTES,
                                             backupCount=config.LOG_BACKUP_COUNT, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(h)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    logging.getLogger("tgview").setLevel(logging.INFO)     # 服务自身日志不受 root 级别影响
    for noisy in ("telethon", "asyncio", "uvicorn.access", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return h
# ---------------- 缓存队列执行核心接线（REQ-1-1-4 切换，2026-12-27） ----------------
# 旧调度族（_queue_*/_q_* 的 walk/lane/调度线程）已删；状态机/监督者/统一执行器
# 见 executor.py。HTTP 契约由 _queue_snapshot_v2 兼容层维持（client.js 零改动）。


def _queue_client_factory(road):
    """条目协程用的"客户端"= 对应路的代理（imgtxt=扫描/图片，video=视频 lane）：
    调用 marshal 到该路 loop；executor 内部状态机不变（REQ-7-1-4/5/6 注入点）。"""
    return ROADS.proxy(road)


async def _queue_pager(cid, scope, cursor):
    """真 telethon 翻页器：返回 (msgs 旧→新, next_cursor)；next_cursor=None 翻完。
    main：get_messages 新→旧翻页，reverse 成旧→新，下一页 offset=本页最旧
    （2026-12-27 修复语义：旧取 msgs[0] 降序位会每页 99 条重复）；
    topic{id}：GetReplies 话题翻页。跑在 executor 的 aux loop 上：经图片文本路代理取数。"""
    client = ROADS.proxy("imgtxt")
    peer = PeerChannel(cid)
    if scope == "main":
        kw = {"limit": 100}
        if cursor:
            kw["offset_id"] = cursor
            kw["max_id"] = cursor
        msgs = list(await client.get_messages(peer, **kw) or [])
        msgs.reverse()
        return msgs, (msgs[0].id if len(msgs) == 100 else None)
    topic = int(scope[len("topic"):])
    kw2 = {"offset_id": cursor or 0, "offset_date": None, "add_offset": 0,
           "max_id": cursor or 0, "min_id": 0, "hash": 0, "limit": 100}
    res = await client(GetRepliesRequest(peer=peer, msg_id=topic, **kw2))
    msgs = list(res.messages or [])
    msgs.reverse()
    return msgs, (msgs[0].id if len(msgs) == 100 else None)


async def _queue_list_topics(client, peer):
    """论坛话题清单（隐藏话题滤除）。"""
    ft = await client(GetForumTopicsRequest(
        peer=peer, offset_date=None, offset_id=0, offset_topic=0, limit=100))
    return [(t.id, txt(getattr(t, "title", None))) for t in (ft.topics or [])
            if not getattr(t, "hidden", False)]


# 测试接缝：TGVIEW_FAST_PACE=1 → 人肉节奏归零（E2E/soak 快跑排水）；不设则保留生产 pacing。
_FAST_PACE = os.environ.get("TGVIEW_FAST_PACE", "") == "1"
_pace_kw = ({"pace_img": (0.0, 0.0), "pace_vid": (0.0, 0.0), "pace_page": (0.0, 0.0)}
            if _FAST_PACE else {})
EXECUTOR = QueueExecutor(
    loop=ROADS.aux_loop,
    journal_path=QUEUE_JSON,
    mirror_dir=MIRROR_DIR,
    bulk_root=BULK_ROOT,
    client_factory=_queue_client_factory,
    peer_factory=lambda cid: PeerChannel(cid),
    pager=_queue_pager,
    list_topics=_queue_list_topics,
    verify=_verify_media,
    banned=lambda cid: int(cid) in _banned(),
    video_downloader=_queue_video_downloader,
    **_pace_kw,
)


def _queue_snapshot_v2():
    """/queue 响应组装：执行器快照（v2 状态机 + run 计数摊平，v1 老条目回退兼容）
    + v1 附加字段（cache_gb / last_scan）+ REQ-7 冻结字段（roads / watchdog / cache_stopped）。"""
    snap = EXECUTOR.snapshot()
    snap["cache_gb"] = _cache_footprint_gb()
    rep = None
    try:
        with open(_VERIFY_REPORT, encoding="utf-8-sig") as f:
            rep = json.load(f)
    except Exception:
        pass
    snap["last_scan"] = ({k: rep.get(k) for k in
                          ("ts", "scanned", "invalid", "deleted", "bytes_freed")}
                         if rep else None)
    snap.update(_queue_frozen_fields())
    # 附加诊断（不改冻结字段）：三路连接健康/队列深度/真重连计数/连续 429——soak 读真重连数，
    # 面板可用于连接健康展示；client.js 忽略未知键，零改动。
    snap["roads_info"] = ROADS.info()
    return snap


def _queue_frozen_fields():
    """REQ-7 /queue 冻结字段（设计 §3.4）：roads 三 key 五枚举 / watchdog ok|halted / cache_stopped 布尔。"""
    return {"roads": ROADS.states(), "watchdog": _watchdog_state(), "cache_stopped": bool(ROADS.cache_stopped)}


def _watchdog_state():
    """看门狗状态由宿主 index.js 落盘（watchdog-state.json）；没有文件 = 正常值守。"""
    try:
        with open(WATCHDOG_STATE_JSON, encoding="utf-8-sig") as f:
            st = json.load(f).get("state")
        return st if st in ("ok", "halted") else "ok"
    except Exception:
        return "ok"


def _queue_set_cache_stopped(flag):
    """/queue stop|start 语义（F-5a）：只停两条缓存路的后台消费——路队列 bg 任务门控 + 执行器停止派发；
    手动下载（队首插队）、在线播放与浏览照走。"""
    ROADS.set_cache_stopped(flag)
    if flag:
        EXECUTOR.stop()
    else:
        EXECUTOR.start()
    return bool(ROADS.cache_stopped)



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
        msg = _browse_call(lambda c: c.get_messages(PeerChannel(cid), ids=mid), label="thumbmsg")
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
            return _browse_call(lambda c: c.download_media(msg, file=target, thumb=idx), timeout=60, label="thumb")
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


# 在线并发流闸门（REQ-7-1-9）：同时播放/填充 ≤ STREAM_MAX_CONCURRENCY（每路管道 ≈16 MiB，合计 ≤32 MiB）
_STREAM_SEM = threading.BoundedSemaphore(config.STREAM_MAX_CONCURRENCY)


class _StreamSlot:
    """acquire(timeout) 失败抛 TimeoutError → 端点回 503 JSON；with 用法自动释放。"""

    def __init__(self, timeout=30):
        self.timeout = timeout
        self.held = False

    def __enter__(self):
        self.held = _STREAM_SEM.acquire(timeout=self.timeout)
        if not self.held:
            raise TimeoutError("too many concurrent streams")
        return self

    def __exit__(self, *a):
        if self.held:
            _STREAM_SEM.release()
            self.held = False
        return False


def _fill_stream_cache(cid, mid, key):
    """后台填流缓存（.part → 转正 + meta），完成后通知 seek 等待者。"""
    cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
    meta_path = cache_path + ".meta"
    part_path = cache_path + ".part"
    ok = False
    slot = _StreamSlot(timeout=595)
    try:
        slot.__enter__()                       # 在线并发流闸门：等不到就告诉等待者失败（回落全量流）
    except TimeoutError:
        _signal_stream_fill(key, False)
        return
    try:
        if os.path.exists(cache_path) and os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8-sig") as f:
                    meta = json.load(f)
                ok = os.path.getsize(cache_path) == int(meta.get("size", -1))
            except Exception:
                ok = False
        if not ok:
            # 流缓存填充（seek 路径）：取消息 + 分片下载都走视频路（手动行为：队首、不受 stop 门控）
            msg = ROADS.call_sync("video", lambda c: _fetch_msg(c, cid, mid), timeout=120,
                                  bg=False, front=True, label="fillmsg-%s-%s" % (cid, mid))
            mime = "video/mp4"
            size = None
            media = getattr(msg, "media", None)
            if type(media).__name__ == "MessageMediaDocument":
                mime = media.document.mime_type or "video/mp4"
                size = getattr(media.document, "size", None)
            elif type(media).__name__ == "MessageMediaVideo":
                size = getattr(media.video, "size", None)
            os.makedirs(STREAM_DIR, exist_ok=True)
            # 并行分片下载（VIDEO_PARTS=4，代理按请求数限流）；_download_parallel 失败会删残件并抛错
            ROADS.call_sync("video", lambda c: _download_parallel(c, msg, part_path, parts=VIDEO_PARTS),
                            timeout=900, bg=False, front=True, label="fill-%s-%s" % (cid, mid))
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
        slot.__exit__()
        _signal_stream_fill(key, ok)


def _signal_stream_fill(key, ok):
    """通知 seek 等待者并释放登记项（容器有界：完成即出队，不再无界驻留）。"""
    with _FILL_LOCK:
        fill = _FILLS.pop(key, None)
    if fill is not None:
        fill["event"].set()


# ===================== 以下为 FastAPI 层 =====================


# =====================================================================
# FastAPI 层（REQ-7-1-7）：~40 端点契约冻结迁移（路径/参数/返回体形状不变）
#  - 浏览端点经浏览路队列（在途=1）查新合并；查新失败/超时 → 本地镜像 + 响应头 X-Tgview-Stale: 1
#    （零缓存返 []，不发 failed 哨兵）；/messages body 恒为 JSON 数组
#  - /queue 新增冻结字段 roads / watchdog / cache_stopped；stop 只停两条缓存路后台消费
#  - _Pipe 落位本模块（有界队列 PIPE_QUEUE_CHUNKS，写满阻塞让位 = 背压）
#  - HTTP 500 一律回 JSON 错误对象；CORS *；仅绑 127.0.0.1
# =====================================================================
import queue as _queuemod
from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse, Response as RawResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
import roads as _roads
from roads import BrowseResult

STALE_HEADER = "X-Tgview-Stale"


def _json(obj, code=200, stale=False):
    """统一 JSON 出口：CORS *；stale 时附响应头 X-Tgview-Stale: 1（additive，body 不变）。"""
    headers = {"Access-Control-Allow-Origin": "*"}
    if stale:
        headers[STALE_HEADER] = "1"
    return JSONResponse(obj, status_code=code, headers=headers)


def _err(msg, code):
    return _json({"error": msg[:300]}, code)


def _body(raw):
    """POST 主体：空 body 当 {}（旧服务语义）；非法 JSON 由异常处理器回 JSON 500。"""
    if not raw:
        return {}
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)


class _Pipe:
    """有界管道：写侧（视频路线程）→ 读侧（HTTP 响应生成器）。
    队列上限 PIPE_QUEUE_CHUNKS 块（≈16 MiB/路）：客户端暂停/读得慢时写侧在 put 上阻塞让位（背压），
    不再无界堆积。读侧退出（客户端断开）→ aborted=True 并排空队列让写侧解阻；写侧见 aborted 即抛错收工。"""

    def __init__(self, maxsize=None):
        self._q = _queuemod.Queue(maxsize=maxsize or config.PIPE_QUEUE_CHUNKS)
        self.aborted = False
        self.written = 0

    def write(self, data):
        if self.aborted:
            raise IOError("client gone (pipe aborted)")
        try:
            self._q.put(data, timeout=1.0)
        except _queuemod.Full:
            # 1s 内读侧没动：再查一次 aborted（读侧退出后由 abort() 排空队列）
            if self.aborted:
                raise IOError("client gone (pipe aborted)")
            self._q.put(data)          # 仍满则继续阻塞让位（真背压）
        self.written += len(data)

    def close(self):
        try:
            self._q.put_nowait(None)
        except _queuemod.Full:
            self.aborted = True        # 队列满时关闭 = 丢弃余块
            self._drain()

    def abort(self):
        self.aborted = True
        self._drain()

    def _drain(self):
        while True:
            try:
                self._q.get_nowait()
            except _queuemod.Empty:
                return

    def __iter__(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            yield item


app = FastAPI(title="tgview_api", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "OPTIONS"],
                   allow_headers=["Content-Type"], max_age=86400)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    """非浏览端点的原有错误语义：HTTP 500 回 JSON 错误对象（非 HTML）。"""
    return _err("%s: %s" % (type(exc).__name__, exc), 500)


@app.options("/{path:path}")
async def _options(path: str):
    """浏览器对带 JSON body 的 POST 先发 CORS 预检；真正的预检由 CORSMiddleware 先答（200），
    这里兜住不带预检头的 OPTIONS（旧服务一律 204 + CORS 头）。"""
    return Response(status_code=204, headers={"Access-Control-Allow-Origin": "*",
                                               "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                                               "Access-Control-Allow-Headers": "Content-Type",
                                               "Access-Control-Max-Age": "86400"})


# ---------------- 浏览路派发辅助 ----------------

def _browse_call(make_coro, timeout=None, label="rpc"):
    """HTTP 线程 → 浏览路队列（在途=1）执行一次 RPC；同步等结果，异常上抛。"""
    def job(c):
        return make_coro(c)
    return ROADS.call_sync("browse", job, timeout=timeout or config.STALE_CHECK_TIMEOUT_S,
                           bg=False, label=label)


def _banned_rows(rows):
    ban = _banned()
    for r in rows:
        r["banned"] = r["id"] in ban
    return rows


def _dialogs_fetch(limit):
    def job(c):
        async def _run():
            return [dialog_row(d) for d in await c.get_dialogs(limit=limit)]
        return _run()
    return job


def _dialogs_rows(limit, folder):
    """/dialogs：查新（经浏览路）→ 写镜像 → 返回；失败回落镜像 + stale；零缓存回落 []。"""
    def _local():
        return _banned_rows(list(_mirror_load(0).get("dialogs") or []))
    rows, stale = _roads.browse_check(ROADS, _dialogs_fetch(limit), _local, label="dialogs")
    if stale:
        return rows, True
    if rows:
        with _MIRROR_LOCK:
            mir2 = _mirror_load(0)
            mir2["dialogs"] = rows
            _mirror_save(0, mir2)
    out_rows = rows
    ban = _banned()
    if ban:
        for r in out_rows:
            r["banned"] = r["id"] in ban
    if folder:
        f = _client_filters(None)
        flt = next((x for x in ((f.filters if f else []) or [])
                    if getattr(x, "id", None) is not None and str(x.id) == folder), None)
        if flt is not None:
            inc = set(peer_ids(getattr(flt, "include_peers", None)))
            exc = set(peer_ids(getattr(flt, "exclude_peers", None)))
            out_rows = [r for r in out_rows if r["id"] in inc and r["id"] not in exc]
    return out_rows, False


def _messages_fetch(cid, limit, before, topic, dir_old, after, want_quotes):
    """构造 /messages 查新 job：返回 (msgs 旧→新, quotes)。"""
    def job(client):
        async def _run():
            if topic:
                tv = int(topic)
                kw2 = {"offset_id": 0, "offset_date": None, "add_offset": 0,
                       "max_id": 0, "min_id": 0, "hash": 0, "limit": limit}
                if before:
                    bv = int(before)
                    kw2["offset_id"] = bv
                    kw2["max_id"] = bv
                res = await client(GetRepliesRequest(peer=PeerChannel(cid), msg_id=tv, **kw2))
                msgs = list(res.messages or [])
                msgs.reverse()                      # GetReplies 回的是新→旧；会话流要旧→新
            elif dir_old:
                if after:
                    msgs = list(await client.get_messages(PeerChannel(cid), min_id=int(after), limit=limit, reverse=True))
                else:
                    msgs = list(await client.get_messages(PeerChannel(cid), limit=limit, reverse=True))
            else:
                kw = {}
                if before:
                    v = int(before)
                    kw = {"offset_id": v, "max_id": v}
                msgs = list(await client.get_messages(PeerChannel(cid), limit=limit, **kw))
                msgs.reverse()
            if not want_quotes:
                return msgs, [None] * len(msgs)
            sem = asyncio.Semaphore(4)              # 引用抓取限流（原 8，压缩请求总量）

            async def _quote(m):
                rid = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
                if not rid:
                    return None
                async with sem:
                    try:
                        return await asyncio.wait_for(client.get_messages(m.peer_id, ids=rid), 5)
                    except Exception:
                        return None
            quotes = await asyncio.gather(*(_quote(m) for m in msgs))
            return msgs, quotes
        return _run()
    return job


def _messages_rows(cid, limit, before, topic, dir_old, after, want_quotes):
    """/messages 浏览路逻辑（不含封禁频道分支）：返回 (rows, stale)。"""
    mkey = str(topic) if topic else "all"

    def _local():
        return _roads.select_page((_mirror_load(cid).get("msgs") or {}).get(mkey) or [], limit, before)

    if topic and dir_old:
        # 最旧优先：首开反向遍历全量写镜像（逐次 RPC 经浏览路队列），之后各页直接走镜像
        try:
            return _topic_oldest_first(cid, int(topic), limit, int(after) if after else None), False
        except Exception:
            return _local(), True

    mir = _mirror_load(cid)
    starter_title = {t.get("top_message"): t.get("title") for t in (mir.get("topics") or []) if t.get("top_message")}

    def row_of(m, q):
        r = msg_row(m, q)
        qt = r.get("quote")
        if isinstance(qt, dict) and not qt.get("text") and not qt.get("kind"):
            t = starter_title.get(qt.get("mid"))
            if t:
                qt["text"] = t[:160]
        return r

    res = _roads.browse_messages(ROADS, cid, mkey, limit=limit, before=before,
                                 fetch_new=_messages_fetch(cid, limit, before, topic, dir_old, after, want_quotes),
                                 row_of=row_of, mirror_load=_mirror_load, mirror_save=_mirror_save)
    if not res.stale:
        try:
            if _chat_in_scope(None, cid):
                _maybe_prefetch(None, cid)
        except Exception:
            pass
    return res.rows, res.stale


def _topics_parse(ft):
    return [{"id": t.id, "title": txt(getattr(t, "title", None)) or f"话题 {t.id}",
             "top_message": getattr(t, "top_message", None)}
            for t in (ft.topics or []) if not getattr(t, "hidden", False)]


def _topics_rows(cid):
    """/topics：查新（经浏览路，12s）→ 写镜像 → 返回带 cached 标记；失败回落镜像 + stale。"""
    mir = _mirror_load(cid)

    def job(c):
        async def _run():
            return _topics_parse(await c(GetForumTopicsRequest(
                peer=PeerChannel(cid), offset_date=None, offset_id=0, offset_topic=0, limit=100)))
        return _run()

    def _mark(rows):
        store = mir.get("msgs") or {}
        for r in rows:
            n = len(store.get(str(r["id"])) or [])
            r["cached"] = n > 0
            r["cached_rows"] = n
        return rows

    def _local():
        rows = mir.get("topics") or []
        if cid in _banned():
            store = mir.get("msgs") or {}
            rows = [r for r in rows if store.get(str(r["id"]))]
        return _mark(list(rows))

    if cid in _banned():
        return _local(), False
    rows, stale = _roads.browse_check(ROADS, job, _local, label="topics-%s" % cid)
    if stale:
        return rows, True
    with _MIRROR_LOCK:
        mir2 = _mirror_load(cid)
        mir2["topics"] = rows
        _mirror_save(cid, mir2)
    return _mark(rows), False


# =====================================================================
# GET 端点
# =====================================================================

@app.get("/filters")
def get_filters():
    def job(c):
        return c(GetDialogFiltersRequest())
    f = _browse_call(job, label="filters")
    rows = []
    for x in (f.filters or []):
        if getattr(x, "id", None) is not None:      # 内置项（Default/SavedMessages）没有 id
            rows.append({"id": x.id, "title": txt(x.title),
                         "include": peer_ids(getattr(x, "include_peers", None)),
                         "exclude": peer_ids(getattr(x, "exclude_peers", None))})
    return _json(rows)


@app.get("/dialogs")
def get_dialogs(limit: int = 60, folder: str | None = None, fresh: str = "0"):
    rows, stale = _dialogs_rows(limit, folder)
    return _json(rows, stale=stale)


@app.get("/channel")
def get_channel(id: int):
    if id in _banned():
        t = ""
        for d in (_mirror_load(0).get("dialogs") or []):
            if d.get("id") == id:
                t = d.get("title") or ""
                break
        return _json({"id": id, "title": t or f"#{id}", "participants": None, "about": "频道被封，仅本地缓存"})

    def job(c):
        async def _run():
            ent = await c.get_entity(PeerChannel(id))
            full = await c(GetFullChannelRequest(ent))
            fc = full.full_chat
            return {"id": id, "title": txt(ent.title),
                    "participants": getattr(fc, "participants_count", None),
                    "about": txt(getattr(fc, "about", ""))}
        return _run()
    return _json(_browse_call(job, label="channel-%s" % id))


@app.get("/messages")
def get_messages(id: int, limit: int = 30, before_id: str | None = None, topic: str | None = None,
                 dir: str = "", after_id: str | None = None, quotes: str = "1"):
    cid = id
    if cid in _banned():
        # 被封频道：纯本地缓存镜像，不碰 Telegram、不算查新失败（不带 stale 头）
        mkey = str(topic) if topic else "all"
        rows = _roads.select_page((_mirror_load(cid).get("msgs") or {}).get(mkey) or [], limit, before_id)
        return _json(rows)
    rows, stale = _messages_rows(cid, limit, before_id, topic, dir == "old", after_id, quotes != "0")
    return _json(rows, stale=stale)


@app.get("/media")
def get_media(chat: int, id: int, topic: str | None = None):
    os.makedirs(CACHE, exist_ok=True)
    path = _media_existing(chat, id) or _bulk_lookup(chat, id)
    if not path:
        if chat in _banned():
            return _err("not cached (banned channel, cache-only)", 404)
        path = ROADS.call_sync("imgtxt", lambda c: _fetch_media_to_cache(c, chat, id, topic),
                               timeout=120, bg=False, front=True, label="media-%s-%s" % (chat, id))
    return _json({"path": path, "size": os.path.getsize(path)})


@app.get("/topics")
def get_topics(id: int):
    rows, stale = _topics_rows(id)
    return _json(rows, stale=stale)


@app.get("/downloads")
def get_downloads():
    with _TASKS_LOCK:
        rows = sorted(TASKS.values(), key=lambda t: -t.get("created", 0))
    mir_cache = {}
    for t in rows:
        if "topic" not in t:
            cid = t.get("chat")
            if cid not in mir_cache:
                mir_cache[cid] = _dl_topic_of(cid, t.get("mid"))
            t["topic"], t["topic_title"] = mir_cache[cid]
    return _json(rows)


@app.get("/cached-videos")
def get_cached_videos():
    return _json(_cached_videos())


@app.get("/cache/stats")
def get_cache_stats():
    return _json(_cache_stats_cached())


@app.get("/banned")
def get_banned():
    return _json(sorted(_banned()))


@app.get("/queue")
def get_queue():
    return _json(_queue_snapshot_v2())


@app.get("/cachedvids")
def get_cachedvids(name: str = "", limit: int = 300):
    lim = min(limit, 500)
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
                out.append({"path": fp, "name": fn, "title": title,
                            "chat": _TITLE_CID_MEM.get(title), "mid": int(m.group(1)) if m else None,
                            "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: -x["mtime"])
    return _json(out[:lim])


@app.get("/prefetch")
def get_prefetch(chat: int):
    return _json(_pf_state(chat) or {"state": "none"})


@app.get("/prefetch/summary")
def get_prefetch_summary():
    with _PF_LOCK:
        vstates = [dict(v) for v in _PFV.values()]
    vtd = sum(v.get("vidsDone", 0) for v in vstates)
    vt = sum(v.get("vids", 0) for v in vstates)
    run = done = tm = ti = td = 0
    states = [s for s in (_pf_state(c) for c in list(_PF_STATE_MEM.keys())) if s]
    for st in states:
        if st.get("state") == "running":
            run += 1
        if st.get("state") == "done":
            done += 1
        if st.get("state") in ("done", "running", "error"):
            tm += st.get("msgs", 0)
            ti += st.get("imgs", 0)
            td += st.get("imgsDone", 0)
    return _json({"chats": len(states), "running": run, "done": done, "msgs": tm, "imgs": ti, "imgsDone": td,
                  "videos": {"done": vtd, "total": vt}})


@app.get("/prefetch/videos")
def get_prefetch_videos(chat: int):
    return _json(_pfv_state(chat) or {"state": "none"})


@app.get("/cache/scope")
def get_cache_scope():
    doc = _scope_load()
    return _json({"ids": doc["ids"], "defaultTitles": DEFAULT_SCOPE_TITLES,
                  "titles": doc.get("titles") or {}, "ts": doc.get("ts") or 0})


@app.get("/avatar")
def get_avatar(id: int):
    os.makedirs(AVATARS, exist_ok=True)
    target = os.path.join(AVATARS, f"{id}.jpg")
    if not (os.path.exists(target) and os.path.getsize(target) > 0):
        with _dl_lock_for(target):
            if not (os.path.exists(target) and os.path.getsize(target) > 0):
                def job(c):
                    async def _run():
                        ent = await c.get_entity(PeerChannel(id))
                        photos = await c.get_profile_photos(ent, limit=1)
                        if photos:
                            await c.download_media(photos[0], file=target)
                        return target
                    return _run()
                try:
                    _browse_call(job, timeout=60, label="avatar-%s" % id)
                except Exception:
                    pass
    if os.path.exists(target) and os.path.getsize(target) > 0:
        with open(target, "rb") as f:
            return RawResponse(f.read(), media_type="image/jpeg", headers={"Access-Control-Allow-Origin": "*"})
    return _err("no avatar", 404)


@app.get("/thread")
def get_thread(id: int, mid: int, topic: str | None = None):
    cid = id
    if cid in _banned():
        return _json((_mirror_load(cid).get("threads") or {}).get(str(mid)) or [])
    mir = _mirror_load(cid)

    def job(client):
        async def _t():
            return await _thread_fetch(client, cid, mid, topic)
        return _t()
    rows_out = None
    try:
        got = _browse_call(job, timeout=120, label="thread-%s-%s" % (cid, mid))
    except Exception:
        got = None
    if got:
        linked, tmsgs, tquotes = got
        paired = sorted(zip(tmsgs, tquotes), key=lambda p: p[0].id)
        rows_out = {"chat": linked, "rows": [msg_row(m, q) for m, q in paired]}
        try:
            in_scope = _chat_in_scope(None, cid)
        except Exception:
            in_scope = False
        if in_scope:
            with _MIRROR_LOCK:
                mir2 = _mirror_load(cid)
                store = mir2.setdefault("threads", {})
                store[str(mid)] = rows_out
                if len(store) > 50:                       # 每频道最多留 50 个话题：超了删最旧
                    for k in list(store.keys())[:len(store) - 50]:
                        del store[k]
                mir2["threads"] = store
                _mirror_save(cid, mir2)
    else:
        rows_out = (mir.get("threads") or {}).get(str(mid))
    if not rows_out:
        return _err("no discussion", 404)
    return _json(rows_out)


async def _thread_fetch(client, cid, mid, topic):
    """/thread 取评论线程（原 Handler 内 _t() 迁出，逻辑不变）。"""
    ent = await client.get_entity(PeerChannel(cid))
    post = await _fetch_msg(client, cid, mid, topic)
    rr = getattr(post, "replies", None) if post is not None else None
    if rr is None or not getattr(rr, "replies", None):
        return None
    linked = getattr(rr, "channel_id", None)
    if not linked:
        full = await client(GetFullChannelRequest(channel=ent))
        linked = getattr(full.full_chat, "linked_chat_id", None)
    if not linked:
        return None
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
        dm = await client(GetDiscussionMessageRequest(peer=PeerChannel(cid), msg_id=mid))
        root = getattr(getattr(dm, "msg", None), "id", None)
    if root is None:
        return None
    res = await client(GetRepliesRequest(peer=peer, msg_id=root, offset_id=0, offset_date=None,
                                         add_offset=0, max_id=0, min_id=0, hash=0, limit=100))
    ids = [getattr(x, "id", None) for x in (res.messages or []) if getattr(x, "id", None)]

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


@app.get("/linkpost")
def get_linkpost(url: str):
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
        return _err("unsupported link", 400)
    hit = _LP_MEM.get(lp_key)
    if hit and _time.monotonic() - hit[0] < 600:
        return _json(hit[1])
    if m_c:
        def job(c):
            async def _lp():
                return await _linkpost_fetch(c, PeerChannel(lp_cid), lp_mid)
            return _lp()
    else:
        def job(c):
            async def _lp():
                return await _linkpost_fetch(c, lp_username, lp_mid)
            return _lp()
    try:
        lp_data = _browse_call(job, timeout=120, label="linkpost")
    except Exception as exc:
        return _err("%s: %s" % (type(exc).__name__, exc), 500)
    if not lp_data:
        return _err("post not found", 404)
    _LP_MEM[lp_key] = (_time.monotonic(), lp_data)
    _mn = _time.monotonic()
    for _k in [k for k, v in _LP_MEM.items() if _mn - v[0] >= 600]:
        del _LP_MEM[_k]
    return _json(lp_data)


async def _linkpost_fetch(client, ent, lp_mid):
    if not isinstance(ent, PeerChannel):
        ent = await client.get_entity(ent)
    post = await client.get_messages(ent, ids=lp_mid)
    if post is None:
        return None
    gid = getattr(post, "grouped_id", None)
    if gid:
        around = await client.get_messages(ent, min_id=max(lp_mid - 15, 1), max_id=lp_mid + 15, limit=50)
        album = [x for x in around if getattr(x, "grouped_id", None) == gid]
        if not any(x.id == post.id for x in album):
            album.append(post)
        album.sort(key=lambda x: x.id)
    else:
        album = [post]
    return {"chat": {"id": ent.id, "title": txt(getattr(ent, "title", ""))},
            "rows": [msg_row(x) for x in album]}


@app.get("/thumb")
def get_thumb(chat: int, id: int):
    return _thumb_impl(chat, id, raw=False)


@app.get("/thumbimg")
def get_thumbimg(chat: int, id: int):
    return _thumb_impl(chat, id, raw=True)


def _thumb_impl(cid, mid, raw):
    _cached = os.path.join(CACHE, f"th_{cid}_{mid}.jpg")
    if os.path.exists(_cached) and os.path.getsize(_cached) > 0:
        return _thumb_serve(_cached, raw)
    _bp = _bulk_thumb(cid, mid)               # th_ 没命中再翻 bulk 归档：图片原片直给，视频抽帧落 th_
    if _bp:
        return _thumb_serve(_bp, raw)
    if cid in _banned():
        return _err("no thumbnail (banned channel, cache-only)", 404)
    try:
        persist = _chat_in_scope(None, cid)
    except Exception:
        persist = False
    path = thumb_path(None, cid, mid, persist)
    try:
        if not path:
            return _err("no thumbnail", 404)
        return _thumb_serve(path, raw)
    finally:
        if not persist and path and path != _cached:
            try:
                os.remove(path)
            except OSError:
                pass


def _thumb_serve(path, raw):
    if not raw:
        return _json({"path": path, "size": os.path.getsize(path)})
    mime = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else {
        ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
    }.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
    with open(path, "rb") as f:
        return RawResponse(f.read(), media_type=mime, headers={"Access-Control-Allow-Origin": "*"})


@app.get("/stream")
def get_stream(request: Request, chat: int, id: int, topic: str | None = None):
    cid, mid = chat, id
    os.makedirs(STREAM_DIR, exist_ok=True)
    cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
    meta_path = cache_path + ".meta"
    # 预抓/下载落盘的原片也认：命中直接本地服务
    mp = _media_existing(cid, mid)
    if mp:
        return _serve_file(request, mp, _mime_from_ext(mp))
    bp = _bulk_lookup(cid, mid)                 # bulk 归档命中：经 manifest 索引直读，不走网络
    if bp:
        return _serve_file(request, bp, _mime_from_ext(bp))
    if os.path.exists(cache_path) and os.path.exists(meta_path):   # 流缓存命中：全程不碰网络
        try:
            with open(meta_path, "r", encoding="utf-8-sig") as f:
                meta = json.load(f)
            if os.path.getsize(cache_path) == int(meta.get("size", -1)):
                return _serve_file(request, cache_path, meta.get("mime") or "video/mp4")
        except Exception:
            pass
    if cid in _banned():
        return _err("not cached (banned channel, cache-only)", 404)
    _rng = (request.headers.get("Range") or "") if request is not None else ""
    _seek = _range_start(_rng)
    if _seek is not None and _seek > 0:
        # seek：single-flight 并行填流缓存后从盘上服务 206（telethon 取不了偏移字节）
        resp = _serve_stream_range(request, cid, mid, _seek)
        if resp is not None:
            return resp
    # 在线渐进式流：取块走视频路，经有界 _Pipe 喂给响应；同步落盘 .part，完整则转正为流缓存
    topic_q = topic
    msg = ROADS.call_sync("video", lambda c: _fetch_msg(c, cid, mid, topic_q), timeout=120,
                          bg=False, front=True, label="streammsg-%s-%s" % (cid, mid))
    media = getattr(msg, "media", None)
    mk = type(media).__name__ if media is not None else ""
    mime = "video/mp4"
    size = None
    if mk == "MessageMediaVideo":
        size = media.video.size
    elif mk == "MessageMediaDocument":
        mime = media.document.mime_type or "video/mp4"
        size = media.document.size
    pipe = _Pipe()
    part_path = cache_path + ".part"
    slot = _StreamSlot(timeout=30)
    try:
        slot.__enter__()                       # 在线并发流 ≤ STREAM_MAX_CONCURRENCY
    except TimeoutError:
        return _err("too many concurrent streams", 503)
    cf = open(part_path, "wb")

    def _produce():
        try:
            _stream_online(cid, mid, topic_q, pipe, msg=msg)
        except Exception as exc:
            print("[stream] %s_%s failed %s: %s" % (cid, mid, type(exc).__name__, exc), flush=True)
        finally:
            pipe.close()

    threading.Thread(target=_produce, daemon=True, name="tgstream").start()

    def _body():
        try:
            for chunk in pipe:
                yield chunk
                try:
                    cf.write(chunk)
                except Exception:
                    pass
        finally:
            # 读侧退出（含客户端断开）：让写侧解阻；落盘残件按体量校验决定转正/丢弃
            pipe.abort()
            slot.__exit__()
            try:
                cf.close()
            except Exception:
                pass
            try:
                if not size or (os.path.exists(part_path) and os.path.getsize(part_path) == int(size)):
                    if os.path.exists(part_path):
                        os.replace(part_path, cache_path)
                        with open(meta_path, "w", encoding="utf-8") as f:
                            json.dump({"size": os.path.getsize(cache_path), "mime": mime}, f)
                        try:
                            _evict_streams_to_cap()
                        except Exception:
                            pass
                        _signal_stream_fill("%s_%s" % (cid, mid), True)
                else:
                    _remove_cached_part(cache_path)
            except Exception:
                pass
    headers = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
    if size:
        headers["Content-Length"] = str(size)
    return StreamingResponse(_body(), media_type=mime, headers=headers)


def _range_start(rng):
    """Range: bytes=N- 的起点 N（单段、非后缀）；其他形态返回 None。"""
    if rng.startswith("bytes="):
        spec = rng[6:].strip()
        if spec and "," not in spec and not spec.startswith("-") and "-" in spec:
            a = spec.partition("-")[0].strip()
            if a.isdigit():
                return int(a)
    return None


def _serve_stream_range(request, cid, mid, seek):
    """Range seek：single-flight 等流缓存填好后从盘上服务 206；失败返回 None（回落全量流）。"""
    cache_path = os.path.join(STREAM_DIR, f"{cid}_{mid}.mp4")
    meta_path = cache_path + ".meta"
    key = f"{cid}_{mid}"
    with _FILL_LOCK:
        fill = _FILLS.get(key)
        if fill is None:
            if len(_FILLS) >= config.FILLS_CAP:          # 容器上限：淘汰最旧登记项
                _FILLS.pop(next(iter(_FILLS)), None)
            fill = {"event": threading.Event()}
            _FILLS[key] = fill
            kick = True
        else:
            kick = False
    if kick:
        threading.Thread(target=_fill_stream_cache, args=(cid, mid, key), daemon=True, name="tgfill").start()
    fill["event"].wait(600)
    if not (os.path.exists(cache_path) and os.path.exists(meta_path)):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8-sig") as f:
            meta = json.load(f)
        if os.path.getsize(cache_path) == int(meta.get("size", -1)):
            return _serve_file(request, cache_path, meta.get("mime") or "video/mp4")
    except Exception:
        pass
    return None


def _serve_file(request, p, mime):
    """带 Range 的本地文件服务（/file 与流缓存共用；单段区间，解析失败回 200 全量）。"""
    size = os.path.getsize(p)
    rng = (request.headers.get("Range") or "") if request is not None else ""
    span = None
    if rng.startswith("bytes=") and size > 0:
        spec = rng[6:].strip()
        if spec and "," not in spec:
            try:
                if spec.startswith("-"):
                    n = int(spec[1:])
                    if n > 0:
                        span = (max(0, size - n), size - 1)
                elif "-" in spec:
                    a, _, b = spec.partition("-")
                    start = int(a) if a.strip() else 0
                    end = int(b) if b.strip() else size - 1
                    if 0 <= start <= end and start < size:
                        span = (start, min(end, size - 1))
            except ValueError:
                span = None
    headers = {"Accept-Ranges": "bytes", "Access-Control-Allow-Origin": "*"}

    def _gen(start, end):
        with open(p, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
    if span:
        start, end = span
        headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)})
        return StreamingResponse(_gen(start, end), status_code=206, media_type=mime, headers=headers)
    headers["Content-Length"] = str(size)
    return StreamingResponse(_gen(0, size - 1) if size else _gen(0, -1), media_type=mime, headers=headers)


@app.get("/file")
def get_file(path: str, request: Request):
    p = os.path.realpath(path)
    with _TASKS_LOCK:
        done_paths = [os.path.realpath(t.get("path") or "") for t in TASKS.values()
                      if t.get("status") == "done" and t.get("path")]
    allowed = (p == CACHE_REAL or p.startswith(CACHE_REAL + os.sep) or p in done_paths)
    if not allowed:
        return _err("path outside cache/downloads", 403)
    mime = "image/jpeg" if p.endswith((".jpg", ".jpeg", ".png")) else \
        ("video/mp4" if p.endswith(".mp4") else "application/octet-stream")
    return _serve_file(request, p, mime)


# =====================================================================
# POST 端点
# =====================================================================

@app.post("/bulkstats")
async def post_bulkstats(request: Request):
    body = _body(await request.body())
    titles = body.get("titles") or []
    chats = {}
    for t in titles[:80]:
        chats[t] = _bulk_folder_stats(t) if t else None
    return _json({"chats": chats})


@app.post("/banned")
async def post_banned(request: Request):
    body = _body(await request.body())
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
    return _json({"ok": True, "banned": sorted(s)})


@app.post("/queue")
async def post_queue(request: Request):
    body = _body(await request.body())
    action = body.get("action") or ""
    qid = body.get("id")
    if action == "add":
        EXECUTOR.add(body.get("cid"), body.get("topic"), body.get("title"))
    elif action == "remove":
        EXECUTOR.item_action(qid, "remove")
    elif action == "cancel":
        EXECUTOR.item_action(qid, "cancel")
    elif action == "retry":
        EXECUTOR.item_action(qid, "retry")
    elif action == "rescan":
        EXECUTOR.item_action(qid, "rescan")
    elif action == "video_min":
        EXECUTOR.set_video_min(body.get("value", 600))
    elif action == "reorder":
        EXECUTOR.reorder(body.get("order") or [])
    elif action == "pause":
        EXECUTOR.pause()
    elif action == "stop":
        _queue_set_cache_stopped(True)
    elif action == "start":
        _queue_set_cache_stopped(False)
    elif action == "clear_done":
        EXECUTOR.clear_done()
    elif action == "scan":
        def _scan_bg():
            try:
                _queue_scan_videos()
            except Exception as exc:
                _wlog("[q] scan exc %s" % type(exc).__name__)
        threading.Thread(target=_scan_bg, daemon=True).start()
    return _json(_queue_snapshot_v2())


@app.post("/cachecheck")
async def post_cachecheck(request: Request):
    body = _body(await request.body())
    title = body.get("title") or ""
    ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
    root = os.path.join(BULK_ROOT, _bulk_sanitize(title, 60))
    mids = _manifest_mids(root)
    for dirpath, _dn, fnames in os.walk(root):
        for fn in fnames:
            m = re.match(r"^(\d+)_", fn)
            if m:
                try:
                    mids.add(int(m.group(1)))
                except ValueError:
                    pass
    return _json({"cached": [i for i in ids if i in mids]})


@app.post("/__dbg")
async def post_dbg(request: Request):
    _dbg_append(_body(await request.body()))
    return _json({"ok": True})


@app.post("/download")
async def post_download(request: Request):
    body = _body(await request.body())
    cid, mid = int(body["chat"]), int(body["id"])
    out = body.get("out")
    key = f"{cid}_{mid}"
    existing = TASKS.get(key)
    if existing:
        st = existing.get("status")
        if st == "done" and os.path.exists(existing.get("path") or ""):
            _ok, _reason = _verify_media(existing["path"])
            if _ok:
                return _json({"task": existing})
            try:
                os.remove(existing["path"])
            except OSError:
                pass
        if st in ("queued", "downloading"):
            return _json({"task": existing})
    try:
        msg = ROADS.call_sync("video", lambda c: _fetch_msg(c, cid, mid, body.get("topic")), timeout=20,
                              bg=False, front=True, label="dlmsg-%s" % key)
    except Exception:
        msg = None
    if msg is None:
        t = {"id": key, "chat": cid, "mid": mid, "name": f"{key}.mp4", "out": out or "",
             "status": "error", "progress": 0, "done": 0, "total": 0, "path": "", "size": 0,
             "message": "消息取不到（mid=%s 不存在、无媒体、无权限或话题扫描超时）" % mid,
             "created": _time.time(), "duration": None, "w": None, "h": None, "title": "",
             "topic": None, "topic_title": None}
        TASKS[key] = t
        _save_tasks()
        return _json({"task": t})
    name = f"{key}.mp4"
    media = getattr(msg, "media", None)
    mk = type(media).__name__ if media is not None else ""
    if mk == "MessageMediaDocument":
        nm = next((a.file.name for a in (media.document.attributes or []) if hasattr(a, "file")), None)
        if nm:
            name = _safe_name(nm, f"{key}.mp4")    # document 文件名可能带路径：消毒后再入库
    elif mk == "MessageMediaPhoto":
        name = f"{key}.jpg"
    t = {"id": key, "chat": cid, "mid": mid, "name": name, "out": out or "", "status": "queued",
         "progress": 0, "done": 0, "total": 0, "path": "", "size": 0, "message": "", "created": _time.time()}
    dur, w, h, title = _dl_meta_of(msg)
    topic_pair = (int(body["topic"]), "") if body.get("topic") else _dl_topic_of(cid, mid)
    t.update(duration=dur, w=w, h=h, title=title, topic=topic_pair[0], topic_title=topic_pair[1])
    with _TASKS_LOCK:
        TASKS[key] = t
    _save_tasks()
    _download_enqueue(key)
    return _json({"task": t})


@app.post("/downloads/delete")
async def post_downloads_delete(request: Request):
    body = _body(await request.body())
    tid = body.get("id")
    with _TASKS_LOCK:
        t = TASKS.pop(tid, None)
    if t is None:
        return _err("no such task", 404)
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
    return _json({"ok": True, "moved": moved})


@app.post("/cached/delete")
async def post_cached_delete(request: Request):
    body = _body(await request.body())
    p = os.path.realpath(body.get("path") or "")
    if not p or not p.startswith(CACHE_REAL + os.sep) or not os.path.isfile(p):
        return _err("invalid path", 400)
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
    _BULK_INDEX_MEM["dir_keys"] = {}       # 下次增量刷新发现索引为空 → 全量重建
    return _json({"ok": True, "moved": dst})


@app.post("/cache/scope")
async def post_cache_scope(request: Request):
    body = _body(await request.body())
    ids = body.get("ids")
    if not isinstance(ids, list):
        return _err("ids list required", 400)
    titles = body.get("titles") if isinstance(body.get("titles"), dict) else None
    doc = _scope_save([str(i) for i in ids], titles)
    return _json({"ok": True, "ids": doc["ids"], "ts": doc["ts"]})


@app.post("/cache/clean")
async def post_cache_clean(request: Request):
    body = _body(await request.body())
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
    return _json({"removed": removed, "stats": _cache_stats()})


@app.post("/prefetch")
async def post_prefetch(request: Request):
    body = _body(await request.body())
    if body.get("all"):
        kicked = []
        ds = _browse_call(lambda c: c.get_dialogs(limit=200), timeout=60, label="dialogs-200")
        n = 0
        for d in ds:
            n += 1
            rid = d.entity.id
            try:
                in_scope = _chat_in_scope(None, rid)
            except Exception:
                in_scope = False
            if in_scope:
                _maybe_prefetch(None, rid, force=True)
                kicked.append(rid)
        return _json({"kicked": kicked, "dialogs": n})
    cid = int(body.get("chat", 0))
    if cid:
        _maybe_prefetch(None, cid, force=bool(body.get("force")))
    return _json({"ok": True, "state": _pf_state(cid) if cid else None})


@app.post("/prefetch/videos")
async def post_prefetch_videos(request: Request):
    body = _body(await request.body())
    cid = int(body.get("chat", 0))
    if cid:
        _maybe_pfvid(cid)                          # 原子检查+登记：running/已排队就不重复起 job
    return _json({"ok": True, "state": _pfv_state(cid) if cid else None})


@app.post("/prefetch/vip")
async def post_prefetch_vip():
    _vip_prefetch_chain()
    return _json({"ok": True, "running": _VIP_CHAIN_RUNNING[0], "chats": VIP_CHAT_IDS})


@app.post("/prefetch/groups")
async def post_prefetch_groups(request: Request):
    body = _body(await request.body())
    return _json({"ok": True, "started": _start_group_prefetch(body.get("titles") or [])})


@app.post("/prefetch/stop")
async def post_prefetch_stop(request: Request):
    body = _body(await request.body())
    chat = body.get("chat")
    if chat:
        with _PF_LOCK:                              # 按频道停：只掐这个频道的预抓 job，别家照跑
            _PF_STOP_CH.add(int(chat))
        return _json({"ok": True, "per_channel": True, "chat": int(chat)})
    _PF_STOP[0] = True
    return _json({"ok": True})


@app.post("/prefetch/day-start")
async def post_prefetch_day_start(request: Request):
    body = _body(await request.body())
    if os.path.exists(_DAY_STOP_PATH):
        return _json({"ok": True, "skipped": "manual-stop"})
    return _json({"ok": True, "skipped": False,
                  "started": _start_group_prefetch(body.get("titles") or ["大大", "VIP", "乱乱"])})


@app.post("/prefetch/day-stop")
async def post_prefetch_day_stop():
    _PF_STOP[0] = True
    try:
        with open(_DAY_STOP_PATH, "w", encoding="utf-8") as f:
            json.dump({"at": _time.time()}, f)
    except OSError:
        pass
    return _json({"ok": True, "manual_stop": True})


@app.post("/prefetch/day-resume")
async def post_prefetch_day_resume(request: Request):
    body = _body(await request.body())
    try:
        os.remove(_DAY_STOP_PATH)
    except OSError:
        pass
    return _json({"ok": True, "started": _start_group_prefetch(body.get("titles") or ["大大", "VIP", "乱乱"])})


@app.post("/play")
async def post_play(request: Request):
    body = _body(await request.body())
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
        return _err("nothing to play", 400)
    if body.get("dry"):
        return _json({"dry": True, "kind": kind, "target": target})
    vlc = _find_vlc()
    if not vlc:
        return _err("vlc not found", 500)
    _child = subprocess.Popen([vlc, target], close_fds=True)
    threading.Thread(target=_raise_window_for_pid, args=(_child.pid,), daemon=True).start()
    return _json({"ok": True, "player": vlc, "kind": kind, "target": target})

# =====================================================================
# 未知端点兜底（必须最后注册：FastAPI 按注册顺序匹配）
# =====================================================================
@app.api_route("/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def _unknown(path: str):
    """未知端点：JSON 404（旧服务语义；FastAPI 默认 404/405 是纯文本）。"""
    return _err("unknown endpoint", 404)
