# -*- coding: utf-8 -*-
"""REQ-7 验收用例共享支撑（内部辅助模块，文件名不以 test_ 开头，pytest 不收集）。

原则：
1. 全程假 Telegram 边界：patch telethon.TelegramClient + 临时假 session.txt，
   任何连接/下载/浏览调用只进 FakeTelegramClient，不发真实 TG 请求、不读真实 session。
2. 临时缓存目录隔离：TGVIEW_CACHE 与模块级 CACHE 等路径常量全部指到 pytest tmp_path，
   绝不触碰 D:\\dsh-tgview-cache。
3. 符号冻结口径（设计 REQ-7-1 §3.8，阿垚缺口拍板 D8(c)(d)(e)）：config 常量名、`ConnectionFactory`
   （roads.py，`get_client(road)`）、`_Pipe`（app.py）、退出码 86/87、halt_reason.json schema 均已冻结，
   用例直接按冻结名断言。其余 Python 层公开符号名（内存守护类名、自重启/通知函数名等）仍未冻结，
   本文件顶部 CANDIDATES 只集中管理这些「未冻结」的候选名；用例只断言文档承诺的行为。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import threading
import time
import types
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import pytest
import telethon
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telethon import sessions as telethon_sessions

# ---- 路径：与仓库现有 test_executor.py 一致，采用 tgview_api 目录平铺导入 ----

REPO_ROOT = Path(__file__).resolve().parents[2]
TGVIEW_DIR = REPO_ROOT / "tgview_api"
for _p in (str(TGVIEW_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

REAL_CACHE_DIR = Path(r"D:\dsh-tgview-cache")

# 固定假会话密钥：用于「session.txt 不落日志」验收断言（非真实凭据）
FAKE_SESSION_SECRET = "FAKE-SESSION-SECRET-DO-NOT-LOG-9f8e7d6c5b4a"

# 文档仍未冻结的 Python 符号候选表（已冻结项：ConnectionFactory / get_client / config 常量 / _Pipe，不再列候选）
CANDIDATES: dict[str, tuple[str, ...]] = {
    "factory": ("ConnectionFactory",),
    "factory_get": (
        "get_client", "get_connection", "client_for", "connection_for",
        "acquire", "get_for_road", "client", "create_client", "connect",
    ),
    "factory_cls_methods": (
        "for_road", "create_for_road", "build_client",
    ),
    "road_runtime": (
        "RoadManager", "RoadsManager", "RoadRuntime", "RoadSupervisor",
        "RoadsRuntime", "RoadHub", "RoadRegistry",
    ),
    "pipe": ("_Pipe",),
    # 整服务标记停钩子登记入口（roads.request_halt 是唯一信号入口；钩子登记名未冻结）
    "halt_hook_setter": ("set_halt_hook", "register_halt_hook", "on_halt"),
    "halt_request": ("request_halt",),
    # 第 4 保险丝触发入口：同槽仍活时重复造新（未冻结，用例仅作条件性触发）
    "factory_rebuild": ("replace", "rebuild", "_build", "build_client", "swap", "recreate"),
    "mem_guard": (
        "MemoryGuard", "MemGuard", "MemoryMonitor", "MemoryWatchdog",
    ),
    "self_restart_fn": (
        "self_restart", "restart_process", "graceful_restart",
        "trigger_self_restart", "restart_self",
    ),
    "commit_reader": (
        "read_commit_bytes", "get_commit_bytes", "commit_bytes",
        "current_commit_bytes", "get_commit_memory", "_commit_bytes",
    ),
    "bulk_refresh": (
        "_bulk_index_incremental", "_bulk_index_refresh", "bulk_index_refresh",
        "_bulk_index_build", "refresh_bulk_index", "update_bulk_index",
    ),
    "log_setup": (
        "setup_logging", "configure_logging", "init_logging", "_setup_logging",
        "_init_logging",
    ),
    "road_status": (
        "roads_status", "roads_snapshot", "status_snapshot", "get_status",
        "status", "snapshot",
    ),
}

# 逻辑路名 → 常见槽位标识候选（文档只用中文「图片文本 / 视频 / 浏览」描述三路）
SLOT_ALIASES: dict[str, tuple[str, ...]] = {
    "imgtxt": ("imgtxt", "img", "image_text", "image", "text", "图片文本", "图片文本路"),
    "video": ("video", "vid", "视频", "视频路"),
    "browse": ("browse", "ui", "浏览", "浏览路"),
}


# ---- 通用工具 ----

def wait_until(cond: Callable[[], bool], timeout: float = 15.0, poll: float = 0.05,
               what: str = "condition") -> None:
    """有界等待条件成立，超时抛 AssertionError。"""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return
        time.sleep(poll)
    raise AssertionError(f"timeout {timeout:.1f}s waiting: {what}")


def resolve_candidate(mod: Any, purpose: str, value_filter: Callable[[Any], bool] | None = None) -> Any:
    """按 CANDIDATES[purpose] 在模块中找第一个存在的候选属性。"""
    names = CANDIDATES[purpose]
    for name in names:
        if hasattr(mod, name):
            val = getattr(mod, name)
            if value_filter is None or value_filter(val):
                return val
    pytest.fail(
        f"未找到「{purpose}」的公开符号（设计未冻结符号名，候选={list(names)}）。"
        f"若开发已采用其他公开名，请仅修改 _acceptance_support.CANDIDATES['{purpose}']。"
    )


def call_bindable(fn: Callable[..., Any], variants: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> Any:
    """用 inspect.signature 只执行第一个参数可绑定的调用变体（内部 TypeError 原样冒出，不吞异常）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        args, kwargs = variants[0]
        return fn(*args, **kwargs)
    bind_errors: list[str] = []
    for args, kwargs in variants:
        try:
            sig.bind(*args, **kwargs)
        except TypeError as exc:
            bind_errors.append(str(exc))
            continue
        return fn(*args, **kwargs)
    raise AssertionError(f"函数 {fn!r} 签名 {sig} 不匹配任何候选参数形式：{bind_errors}")


def find_config_values(config_mod: Any, predicate: Callable[[Any], bool]) -> list[Any]:
    """在 config 模块全部非 dunder 非 callable 属性里找满足条件的值（不依赖未冻结常量名）。"""
    out = []
    for name, val in vars(config_mod).items():
        if name.startswith("__") or callable(val) or inspect.ismodule(val):
            continue
        try:
            if predicate(val):
                out.append(val)
        except TypeError:
            continue
    return out


# ---- 假 Telegram 对象与客户端 ----

class MessageMediaPhoto:
    """与 test_executor.py 一致的假图片媒体（类名 duck-typing 匹配）。"""

    def __init__(self, size: int = 100_000) -> None:
        self.photo = types.SimpleNamespace(sizes=[types.SimpleNamespace(size=size)])


class MessageMediaVideo:
    """假视频媒体。"""

    def __init__(self, size: int = 2 * 1024 * 1024, duration: int = 60) -> None:
        self.video = types.SimpleNamespace(size=size, duration=duration, width=640, height=360)


class FakeMsg:
    """假消息对象：支持 server/executor 读取的 id/text/date/media/views 等字段。"""

    def __init__(self, mid: int, media: Any = None, text: str = "") -> None:
        self.id = mid
        self.media = media
        self.text = text
        self.message = text
        self.date = datetime(2026, 12, 28, 12, 0, 0)
        self.views = 1
        self.grouped_id = None
        self.replies = None
        self.reply_to = None


class FakeStringSession:
    """替代 telethon StringSession，不解码真实 session 字符串、不碰真实 session.txt。"""

    def __init__(self, string: str | None = None) -> None:
        self._string = string or ""

    def save(self) -> str:
        return self._string

    def __repr__(self) -> str:
        # 若业务代码粗心地 logger.info(f"session={sess}") 会直接把会话字符串带进日志，测试据此抓泄密
        return self._string


class TgScenario:
    """一个测试内所有假 client 共享的场景状态与调用账本（线程安全）。

    on_call: 可选回调 async fn(client, kind, info) -> Any；
        返回非 None 则直接作为结果；抛异常则注入故障；返回 None 走默认行为。
    on_download: 可选回调 async fn(client, msg, target) -> Any；
        target 可能是路径字符串或文件型对象（pipe），返回非 None 作为 download_media 结果。
    """

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.clients_created: list[FakeTelegramClient] = []
        self.calls: list[dict[str, Any]] = []
        self.downloads: list[tuple[int, str, int]] = []  # (client_id, kind_desc, mid)
        self.channels: dict[int, dict[str, Any]] = {}
        self.on_call: Callable[..., Any] | None = None
        self.on_download: Callable[..., Any] | None = None
        self.session_file = self.cache_dir / "session.txt"
        self.session_file.write_text(FAKE_SESSION_SECRET, encoding="utf-8")

    def add_channel(self, cid: int, title: str, msgs: list[FakeMsg]) -> None:
        self.channels[cid] = {"id": cid, "title": title, "messages": list(msgs)}

    def make_client(self, *args: Any, **kwargs: Any) -> "FakeTelegramClient":
        with self._lock:
            cl = FakeTelegramClient(self, len(self.clients_created) + 1)
            self.clients_created.append(cl)
            return cl

    def record(self, cl: "FakeTelegramClient", kind: str, **info: Any) -> None:
        with self._lock:
            self.calls.append({
                "kind": kind, "client_id": cl.client_id,
                "thread": threading.current_thread().name, "ts": time.monotonic(), **info,
            })

    def calls_of(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [c for c in self.calls if kind is None or c["kind"] == kind]

    def messages_for(self, peer: Any) -> list[FakeMsg]:
        cid = _extract_cid(peer)
        ch = self.channels.get(cid)
        return list(ch["messages"]) if ch else []


class FakeTelegramClient:
    """假 telethon 客户端：内存状态可控，支持浏览查新、媒体下载与分片流（不写死内部实现）。"""

    def __init__(self, scenario: TgScenario, client_id: int) -> None:
        self.scenario = scenario
        self.client_id = client_id
        self._connected = True
        self.downloads: list[tuple[int, str]] = []
        self.iter_chunk_calls = 0

    async def connect(self) -> None:
        self.scenario.record(self, "connect")
        if self.scenario.on_call:
            res = self.scenario.on_call(self, "connect", {})
            if inspect.isawaitable(res):
                await res
        self._connected = True

    async def disconnect(self) -> None:
        self.scenario.record(self, "disconnect")
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def force_disconnect_for_test(self) -> None:
        self._connected = False

    async def __call__(self, request: Any, **kw: Any) -> Any:
        name = type(request).__name__
        self.scenario.record(self, "rpc", rpc=name, offset_id=getattr(request, "offset_id", 0))
        if self.scenario.on_call:
            res = await self._maybe_await(self.scenario.on_call(
                self, "rpc",
                {"rpc": name, "request": request, "offset_id": getattr(request, "offset_id", 0)},
            ))
            if res is not None:
                return res
        # 常见 RPC 默认返回（浏览查新 GetHistory / GetReplies / FullChannel）
        if "GetHistory" in name or "GetReplies" in name:
            cid = _extract_cid(getattr(request, "peer", None))
            msgs = self.scenario.messages_for(cid)
            return types.SimpleNamespace(messages=msgs, count=len(msgs), topics=None)
        if "GetFullChannel" in name:
            return types.SimpleNamespace(full_chat=types.SimpleNamespace(participants_count=10, about=""))
        if "GetForumTopics" in name:
            t1 = types.SimpleNamespace(id=1, title="话题1", top_message=1)
            t2 = types.SimpleNamespace(id=2, title="话题2", top_message=2)
            return types.SimpleNamespace(topics=[t1, t2], messages=[], count=2)
        return types.SimpleNamespace(messages=[], count=0)

    async def get_messages(self, peer: Any = None, limit: int = 20, offset_id: int = 0,
                           max_id: int = 0, min_id: int = 0, reverse: bool = False,
                           ids: Any = None, **kw: Any) -> Any:
        self.scenario.record(self, "get_messages", peer=_extract_cid(peer), limit=limit,
                             offset_id=offset_id, ids=ids)
        if self.scenario.on_call:
            info = {"limit": limit, "offset_id": offset_id, "max_id": max_id,
                    "min_id": min_id, "reverse": reverse, "ids": ids, "peer": peer}
            res = await self._maybe_await(self.scenario.on_call(self, "get_messages", info))
            if res is not None:
                return res
        msgs = self.scenario.messages_for(peer)
        if ids is not None:
            id_set = {ids} if isinstance(ids, int) else set(ids)
            return [m for m in msgs if m.id in id_set]
        if min_id:
            msgs = [m for m in msgs if m.id > min_id]
        if offset_id:
            msgs = [m for m in msgs if m.id < offset_id]
        if reverse:
            msgs = sorted(msgs, key=lambda m: m.id)[:limit]
        else:
            msgs = sorted(msgs, key=lambda m: m.id, reverse=True)[:limit]
            msgs.reverse()
        return msgs

    async def get_dialogs(self, limit: int = 60, **kw: Any):
        self.scenario.record(self, "get_dialogs", limit=limit)
        if self.scenario.on_call:
            res = await self._maybe_await(self.scenario.on_call(self, "get_dialogs", {"limit": limit}))
            if res is not None:
                return res
        return [types.SimpleNamespace(id=cid, title=ch["title"], entity=types.SimpleNamespace(id=cid, title=ch["title"]))
                for cid, ch in self.scenario.channels.items()][:limit]

    def iter_messages(self, peer: Any = None, limit: int = 100, offset_id: int = 0,
                      min_id: int = 0, reverse: bool = False, **kw: Any):
        self.scenario.record(self, "iter_messages", peer=_extract_cid(peer), limit=limit,
                             offset_id=offset_id)

        async def _gen():
            if self.scenario.on_call:
                res = await self._maybe_await(self.scenario.on_call(
                    self, "iter_messages",
                    {"limit": limit, "offset_id": offset_id, "min_id": min_id, "reverse": reverse},
                ))
                if res is not None:
                    for m in res:
                        yield m
                    return
            msgs = self.scenario.messages_for(peer)
            if offset_id:
                msgs = [m for m in msgs if m.id < offset_id]
            msgs = sorted(msgs, key=lambda m: m.id, reverse=not reverse)[:limit]
            for m in msgs:
                yield m

        return _gen()

    async def download_media(self, msg: Any, file: Any = None, part_size_kb: int | None = None,
                             progress_callback: Callable[..., Any] | None = None,
                             **kw: Any) -> Any:
        mid = getattr(msg, "id", 0)
        target_desc = file if isinstance(file, str) else getattr(file, "name", "<stream-pipe>")
        self.scenario.record(self, "download_media", mid=mid, target=str(target_desc),
                             part_size_kb=part_size_kb)
        self.downloads.append((mid, str(target_desc)))
        self.scenario.downloads.append((self.client_id, "download_media", mid))
        if self.scenario.on_download:
            res = self.scenario.on_download(self, msg, file)
            res = await self._maybe_await(res)
            if res is not None:
                return res
        payload = b"x" * 64 * 1024
        if hasattr(file, "write"):
            out = file.write(payload)
            if inspect.isawaitable(out):
                await out
            if progress_callback:
                progress_callback(len(payload), len(payload))
            return None
        if isinstance(file, (str, os.PathLike)):
            p = str(file)
            os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
            with open(p, "wb") as f:
                f.write(payload)
            if progress_callback:
                progress_callback(len(payload), len(payload))
            return p
        return None

    def _iter_download(self, location: Any = None, offset: int = 0, stride: int = 0,
                       chunk_size: int = 262144, request_size: int = 262144,
                       file_size: int = 1024 * 1024, **kw: Any):
        return self._iter_bytes(file_size, chunk_size, stride or chunk_size, offset)

    def iter_download(self, msg: Any = None, chunk_size: int = 262144,
                      request_size: int = 262144, offset: int = 0, **kw: Any):
        size = 1024 * 1024
        media = getattr(msg, "media", None)
        if media is not None and getattr(media, "video", None) is not None:
            size = int(getattr(media.video, "size", size) or size)
        # 分片流路径也走 on_call 故障注入钩子（kind="iter_download"），钩子抛错即注入 429/断连等故障
        if self.scenario.on_call:
            res = self.scenario.on_call(self, "iter_download",
                                        {"mid": getattr(msg, "id", 0), "offset": offset})
            if inspect.isawaitable(res):
                async def _wrap_gen():
                    await res
                    async for chunk in self._iter_bytes(size, chunk_size, request_size, offset):
                        yield chunk
                return _wrap_gen()
            if res is not None:
                async def _res_gen():
                    for chunk in res:
                        yield chunk
                return _res_gen()
        return self._iter_bytes(size, chunk_size, request_size, offset)

    async def _iter_bytes(self, size: int, chunk_size: int, stride: int, offset: int):
        pos = offset
        total = 0
        while pos < size:
            n = min(chunk_size, size - pos)
            yield b"v" * n
            pos += stride
            total += n
            if total >= size:
                break

    @staticmethod
    async def _maybe_await(val: Any) -> Any:
        if inspect.isawaitable(val):
            return await val
        return val


def _extract_cid(peer: Any) -> int:
    if peer is None:
        return 0
    if isinstance(peer, int):
        return peer
    for attr in ("channel_id", "chat_id", "id"):
        if hasattr(peer, attr):
            return int(getattr(peer, attr))
    return 0


# ---- 镜像种子与隔离环境 ----

def mirror_row(mid: int, text: str = "") -> dict[str, Any]:
    """与 server.msg_row 基础键一致的本地镜像行。"""
    return {
        "id": mid, "date": "2026-12-28T12:00:00", "text": text,
        "views": None, "media": None, "quote": None, "gid": None,
    }


def seed_mirror(cache_dir: Path, cid: int, rows: list[dict[str, Any]]) -> Path:
    """写入 mirror/{cid}.json 种子（格式 = 现有 mirror v1：msgs.all）。"""
    mdir = Path(cache_dir) / "mirror"
    mdir.mkdir(parents=True, exist_ok=True)
    p = mdir / f"{cid}.json"
    p.write_text(json.dumps({"msgs": {"all": rows}}, ensure_ascii=False), encoding="utf-8")
    return p


def read_mirror_rows(cache_dir: Path, cid: int, scope: str = "all") -> list[dict[str, Any]]:
    p = Path(cache_dir) / "mirror" / f"{cid}.json"
    if not p.exists():
        return []
    doc = json.loads(p.read_text(encoding="utf-8-sig"))
    return (doc.get("msgs") or {}).get(scope) or []


def _local_modules() -> list[Any]:
    out = []
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and str(TGVIEW_DIR) in str(Path(f).resolve()):
            out.append(mod)
    return out


def patch_fake_telegram(monkeypatch: pytest.MonkeyPatch, scenario: TgScenario) -> None:
    """把当前已加载与后续加载模块的 TG 出口全部接到假客户端 + 临时缓存目录。

    安全说明：旧版 server.py 模块顶层会起 5 个 worker 线程，故任何加载 server 的操作
    都必须在调用本函数之后进行（见 load_server_safely），保证 worker 只连假客户端。
    """
    cd = scenario.cache_dir
    assert cd.resolve() != REAL_CACHE_DIR.resolve(), "禁止把测试缓存目录指向真实 D 盘缓存"
    monkeypatch.setenv("TGVIEW_CACHE", str(cd))

    monkeypatch.setattr(telethon, "TelegramClient", scenario.make_client, raising=False)
    monkeypatch.setattr(telethon_sessions, "StringSession", FakeStringSession, raising=False)
    monkeypatch.setattr("telethon.sessions.string.StringSession", FakeStringSession, raising=False)

    paths = {
        "CACHE": cd,
        "CACHE_REAL": cd,
        "MIRROR_DIR": cd / "mirror",
        "STREAM_DIR": cd / "streams",
        "DOWNLOADS_JSON": cd / "downloads.json",
        "BANNED_JSON": cd / "banned.json",
        "AVATARS": cd / "avatars",
        "BULK_ROOT": cd / "bulk",
        "SKILL_SESSION": scenario.session_file,
        # 运行时标记文件（§3.3 冻结：均在缓存目录）——同样隔离到临时目录，绝不写真实 D 盘
        "PID_FILE": cd / "server.pid",
        "HALT_REASON_JSON": cd / "halt_reason.json",
        "WATCHDOG_STATE_JSON": cd / "watchdog-state.json",
        "LOG_DIR": cd,
        "LOG_FILE": cd / "server.log",
    }
    for mod in _local_modules():
        if hasattr(mod, "TelegramClient"):
            monkeypatch.setattr(mod, "TelegramClient", scenario.make_client, raising=False)
        if hasattr(mod, "StringSession"):
            monkeypatch.setattr(mod, "StringSession", FakeStringSession, raising=False)
        for attr, val in paths.items():
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)


def load_server_safely(monkeypatch: pytest.MonkeyPatch, scenario: TgScenario) -> Any:
    """安全加载业务模块 app（K7 后业务与端点全在 app.py，server.py 仅薄入口）：先 patch 假 TG 与临时 CACHE 再 import，杜绝 import 期连真 TG/真盘。函数名沿用历史（load_server_safely），实际返回 app 模块，供用例取业务符号（_DL_LOCKS/_FILLS/_dl_lock_for 等）。"""
    import importlib
    patch_fake_telegram(monkeypatch, scenario)
    app_mod = importlib.import_module("app")
    patch_fake_telegram(monkeypatch, scenario)
    return app_mod


def get_fastapi_app(app_module: Any) -> FastAPI:
    """在 app 模块中定位 FastAPI 实例（按类型识别，不依赖变量名）。"""
    for v in vars(app_module).values():
        if isinstance(v, FastAPI):
            return v
    pytest.fail("app.py 中未找到 FastAPI 实例（设计要求 F-8：app.py 承载 FastAPI app）")


# ---- 响应形状辅助（D1 / D8(g)：过期标记只走 HTTP 响应头 X-Tgview-Stale: 1） ----

STALE_HEADER = "x-tgview-stale"


def is_stale_response(resp: Any) -> bool:
    """按冻结契约判断浏览响应是否带过期标记：仅看响应头 X-Tgview-Stale: 1（additive，body 恒为 JSON 数组）。"""
    headers = getattr(resp, "headers", {}) or {}
    return str(headers.get(STALE_HEADER, "")).strip().lower() in ("1", "true", "yes")


def extract_rows_and_stale(resp: Any) -> tuple[list[Any] | None, bool, Any]:
    """从 /messages 响应提取 (消息行列表, 是否 stale, 原始 payload)。

    冻结契约（设计 §3.4，D1/D8(g)）：
    - body 恒为 JSON 消息数组（本地有镜像 → 镜像数组；本地零缓存且查新失败 → 空列表 []）；
    - 过期标记只通过 HTTP 响应头 `X-Tgview-Stale: 1` 传递，body 内不出现任何 _stale 字段；
    - 浏览查新路径不再使用 failed 哨兵对象——若 body 是 dict（含 {"failed": true}）即契约破坏，返回 rows=None。
    """
    payload = resp.json()
    stale = is_stale_response(resp)
    if isinstance(payload, list):
        return payload, stale, payload
    return None, stale, payload


# ---- 内部 Python 接口适配（供少量必须直接测工厂/管线的单元验收用例调用） ----

def run_sync(val: Any, timeout: float = 15.0) -> Any:
    """若返回值是协程则在独立 loop 上跑到完成，否则原样返回（兼容同步/异步工厂方法）。"""
    if not inspect.isawaitable(val):
        return val
    async def _wrap():
        return await asyncio.wait_for(val, timeout=timeout)
    return asyncio.run(_wrap())


class FactoryAdapter:
    """连接工厂适配器：只包装「按槽位获取连接」一种调用，用例断言只针对外部可观测计数与报错停。"""

    def __init__(self, factory_obj: Any) -> None:
        self.obj = factory_obj

    def _resolve_method(self) -> Callable[..., Any]:
        for mname in CANDIDATES["factory_get"] + CANDIDATES["factory_cls_methods"]:
            if hasattr(self.obj, mname) and callable(getattr(self.obj, mname)):
                return getattr(self.obj, mname)
        if callable(self.obj):
            return self.obj
        pytest.fail(f"连接工厂对象 {type(self.obj)} 上找不到获取连接的公开方法")

    def get(self, slot: str) -> Any:
        aliases = SLOT_ALIASES.get(slot, (slot,))
        fn = self._resolve_method()
        last_exc: Exception | None = None
        for a in aliases:
            variants = [
                ((a,), {}), ((), {"road": a}), ((), {"slot": a}),
                ((), {"kind": a}), ((), {"name": a}), ((), {"purpose": a}),
            ]
            try:
                return run_sync(call_bindable(fn, variants))
            except (ValueError, KeyError) as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        pytest.fail(f"槽位 {slot} 的所有调用变体均不可绑定")


def build_factory(roads_mod: Any, monkeypatch: pytest.MonkeyPatch) -> FactoryAdapter:
    """构造连接工厂实例（优先工厂类无参构造，回退模块级工厂/建连函数）。"""
    names = CANDIDATES["factory"]
    for name in names:
        cand = getattr(roads_mod, name, None)
        if not isinstance(cand, type):
            continue
        try:
            sig = inspect.signature(cand)
        except (TypeError, ValueError):
            return FactoryAdapter(cand())
        for args, kwargs in [ ((), {}), ((), {"max_connections": 3}), ((), {"slots": 3}) ]:
            try:
                sig.bind(*args, **kwargs)
            except TypeError:
                continue
            return FactoryAdapter(cand(*args, **kwargs))
    for fname in ("create_factory", "get_factory", "default_factory", "factory",
                  "get_client", "create_client"):
        f = getattr(roads_mod, fname, None)
        if callable(f):
            try:
                inspect.signature(f).bind()
            except (TypeError, ValueError):
                return FactoryAdapter(f)
            return FactoryAdapter(f())
    pytest.fail(f"roads.py 未找到连接工厂（候选={list(names)} 或模块级 get_client/create_client）")


def find_pipe_class() -> Any:
    """返回冻结位置的 _Pipe 类（设计 §3.8：`tgview_api/app.py` 中的 `_Pipe`；server.py 旧内嵌无上限 _Pipe 已删除）。"""
    import importlib
    try:
        mod = importlib.import_module("app")
    except ImportError as exc:
        pytest.fail(f"app.py 未能导入，无法定位冻结的 _Pipe：{exc}")
    for name in CANDIDATES["pipe"]:
        if hasattr(mod, name):
            return getattr(mod, name)
    pytest.fail(f"app.py 中未找到冻结的 _Pipe 类（候选={list(CANDIDATES['pipe'])}）")


class ExitTrap:
    """观测进程级退出/自重启动作的拦截器（D5/D6 标记停验收用）。

    拦截 sys.exit / os._exit / os.execv / os.execve（可选再包模块级 restart 类函数），只记录
    被调用的标签与退出码，并抛哨兵 BaseException 终止当前调用线程——绝不真的退出或 exec 替换 pytest 进程。
    用法：with ExitTrap(monkeypatch, modules=(app_mod, roads_mod)) as trap: ... ；trap.calls 形如
    ["sys.exit(87)", "os._exit(86)", "os.exec", "roads.restart_self"]；trap.exit_codes 为解析出的数值退出码。
    """

    class Trapped(BaseException):
        pass

    def __init__(self, monkeypatch: pytest.MonkeyPatch | None = None, modules: tuple[Any, ...] = ()) -> None:
        self.calls: list[str] = []
        self.exit_codes: list[int | None] = []
        self._mp = monkeypatch
        self._modules = modules
        self._saved: list[tuple[Any, str, Any]] = []

    def _record(self, label: str, code: Any = None) -> None:
        self.calls.append(label if code is None else f"{label}({code})")
        try:
            self.exit_codes.append(int(code) if code is not None else None)
        except (TypeError, ValueError):
            self.exit_codes.append(None)

    def _patch(self, obj: Any, name: str, fn: Any) -> None:
        self._saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, fn)

    def __enter__(self) -> "ExitTrap":
        trap = self

        def fake_exit(code: Any = 0):
            trap._record("sys.exit", code)
            raise trap.Trapped()

        def fake_os_exit(code: int):
            trap._record("os._exit", code)
            raise trap.Trapped()

        def fake_exec(*a: Any):
            trap._record("os.exec")
            raise trap.Trapped()

        def fake_kill(pid: int, sig: int):
            if pid in (os.getpid(), 0):
                trap._record("os.kill-self", sig)
                raise trap.Trapped()
            return trap._orig_kill(pid, sig)

        self._patch(sys, "exit", fake_exit)
        self._patch(os, "_exit", fake_os_exit)
        self._patch(os, "execv", fake_exec)
        self._patch(os, "execve", fake_exec)
        self._orig_kill = os.kill
        self._patch(os, "kill", fake_kill)
        # 模块级 restart 类函数：被调用即记为「自动重启动作」（D6 禁止），不执行其函数体
        for mod in self._modules:
            for name in CANDIDATES["self_restart_fn"]:
                fn = getattr(mod, name, None)
                if callable(fn):
                    def make_restart_wrapper(label: str):
                        def wrapper(*a: Any, **kw: Any):
                            trap._record(label)
                            raise trap.Trapped()
                        return wrapper
                    self._patch(mod, name, make_restart_wrapper(f"{mod.__name__}.{name}"))
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        for obj, name, orig in reversed(self._saved):
            try:
                setattr(obj, name, orig)
            except Exception:
                pass
        return exc_type is not None and issubclass(exc_type, self.Trapped)

    # ---- 读取辅助 ----
    @property
    def restart_calls(self) -> list[str]:
        """非标记停的退出/重启动作：exec、自杀信号、restart 函数、以及非 86/87 的退出码。"""
        return [c for c in self.calls
                if c.startswith(("os.exec", "os.kill-self")) or ".restart" in c or "_restart" in c
                or (c.startswith(("sys.exit", "os._exit")) and not c.endswith("(86)") and not c.endswith("(87)"))]


def observe_halt_hook(roads_mod: Any) -> list[tuple[str, Any]]:
    """包装 roads 的整服务标记停钩子（唯一信号入口 request_halt → 钩子），记录 (reason, wait_seconds) 调用账本，
    原钩子（若有）照常执行，以便 halt_reason.json / 进度落盘 / 干净停等真实行为仍被验收。返回账本 list。"""
    ledger: list[tuple[str, Any]] = []
    setter = None
    for name in CANDIDATES["halt_hook_setter"]:
        if callable(getattr(roads_mod, name, None)):
            setter = getattr(roads_mod, name)
            break
    if setter is None:
        return ledger
    hook_attr = next((n for n in ("_HALT_HOOK", "halt_hook", "_halt_hook")
                      if hasattr(roads_mod, n)), None)
    orig = getattr(roads_mod, hook_attr, None) if hook_attr else None

    def wrapped(reason, wait_seconds):
        ledger.append((str(reason), wait_seconds))
        if callable(orig):
            return orig(reason, wait_seconds)
        return None

    setter(wrapped)
    return ledger


class SafeStopIntercept:
    """拦截 sys.exit / os._exit / 自杀信号，防止「第 4 次建连=报错+停」的停把整个 pytest 进程杀掉。

    用法：with SafeStopIntercept() as box: 调用第 4 次建连；box.exited 记录是否触发停止退出。
    """

    class ProcessExitSignal(BaseException):
        pass

    def __init__(self) -> None:
        self.exited = False
        self.code: Any = None
        self._orig_exit = sys.exit
        self._orig_os_exit = os._exit
        self._orig_kill = os.kill

    def __enter__(self) -> "SafeStopIntercept":
        box = self

        def fake_exit(code: Any = 0) -> Any:
            box.exited = True
            box.code = code
            raise SafeStopIntercept.ProcessExitSignal()

        def fake_os_exit(code: int) -> Any:
            box.exited = True
            box.code = code
            raise SafeStopIntercept.ProcessExitSignal()

        def fake_kill(pid: int, sig: int) -> Any:
            if pid in (os.getpid(), 0):
                box.exited = True
                box.code = sig
                raise SafeStopIntercept.ProcessExitSignal()
            return box._orig_kill(pid, sig)

        sys.exit = fake_exit
        os._exit = fake_os_exit
        os.kill = fake_kill
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        sys.exit = self._orig_exit
        os._exit = self._orig_os_exit
        os.kill = self._orig_kill
        if exc_type is self.ProcessExitSignal:
            self.exited = True
            return True
        return False


def assert_no_breaking_diff(before: Any, after: Any, path: str = "$") -> None:
    """数据保全（验收标准 9）：原快照的键不丢、类型不被破坏、列表长度不缩水；允许 additive 新键。

    queue.json 条目 running 状态在重启后按 REQ-1 规则允许回到 pending/running（status 值允许变），
    但对 dict/list/基础类型结构与原有键集合做严格保持检查（status 的枚举值由业务逻辑断言另测）。
    """
    assert after is not None, f"{path} 整体丢失"
    assert isinstance(before, type(after)), f"{path} 类型从 {type(before)} 变为 {type(after)}"
    if isinstance(before, dict):
        for k, bv in before.items():
            assert k in after, f"{path} 原有键 {k!r} 丢失（破坏性 schema 变更）"
            assert_no_breaking_diff(bv, after[k], f"{path}.{k}")
    elif isinstance(before, list):
        assert len(after) >= len(before), f"{path} 列表元素减少：{len(before)} -> {len(after)}"
        # 按 id 对齐比对已有元素（若元素带 id），否则按位置
        if before and all(isinstance(x, dict) and "id" in x for x in before):
            amap = {x["id"]: x for x in after}
            for item in before:
                assert item["id"] in amap, f"{path} 原有条目 id={item['id']} 丢失"
                assert_no_breaking_diff(item, amap[item["id"]], f"{path}[{item['id']}]")
        else:
            for i, bv in enumerate(before):
                assert_no_breaking_diff(bv, after[i], f"{path}[{i}]")
    elif isinstance(before, (int, float, str, bool)) or before is None:
        if before is not None:
            assert isinstance(after, type(before)) or (
                isinstance(before, (int, float)) and isinstance(after, (int, float))
            ), f"{path} 标量类型变化"
