"""roads.py — 连接工厂 + 三路线程框架（REQ-7-1-2）。

硬规则（设计 REQ-7-1 §3.2 / §4 不变量 1、2、4、6、12）：
  - 全代码库唯一造连处 = ConnectionFactory._build；3 个具名单例槽 imgtxt / video / browse，
    启动各建一次、终身持有；get_client(road) 只取槽内单例、不新建。
  - 重连 = 槽内换人：该槽标断 → 关旧 client、丢引用 → 同一槽建新；一个槽任意时刻活连接 ≤1。
  - 第 4 保险丝：未知槽键 / 同槽重复造新 → 工厂拒绝 + 大声告警（ERROR 日志 + alert 钩子）
    + 只停该槽那一路（roads.<该路> = halted），其余两路照跑、进程不退出。
  - 每路一个线程 + 自有 asyncio loop + 任务队列；干活前验连，不健康则经工厂槽内换人并按
    RECONNECT_BACKOFF（5→10→30→60s 封顶）退避重连，期间路状态 waiting_conn、队列显式等待。
  - 429：各路累计「连续」429 次数（非 429 的成功请求清零）；未达阈值该路短暂退避（circuit_open）；
    任一路连续 WATCHDOG_429_MAX_CONSECUTIVE 次 → request_halt("rate_limit_429", T) 整服务标记停信号。
  - cache_stopped：只拦 bg=True 的后台缓存任务（imgtxt / video 两路），手动任务（front 插队）与浏览路不受影响。
  - 监督互守：RoadManager 看门线程重启死掉的路线程；路线程每轮检查看门线程、死了就拉起。
  - 本模块不持有任何 Telegram 业务逻辑；业务 job 由 app.py 以 `async def job(client)` 形式提交。
"""
import asyncio
import collections
import concurrent.futures
import logging
import os
import threading
import time

import config

log = logging.getLogger("tgview.roads")

ROADS = ("imgtxt", "video", "browse")
ROAD_STATES = ("idle", "working", "waiting_conn", "circuit_open", "halted")
CONNECT_TIMEOUT_S = 60.0
RPC_TIMEOUT_S = 90.0       # 单次路任务（RPC/下载调用）封顶，沿用 REQ-1 的 90s 口径；长任务显式传 timeout


# ---- 异常语义 ----
class RoadError(RuntimeError):
    """路级错误基类。"""


class RoadHalted(RoadError):
    """该路已被保险丝停（halted），不再接受新工作。"""


class RoadUnavailable(RoadError):
    """路连接不可用 / 重连未完成，本次任务未能执行。"""


class RoadPreempted(RoadError):
    """在跑的后台任务被队首插队硬砍（.part 已由 on_cancel 清理，不转正）。"""


class ServiceHaltRequested(RoadError):
    """整服务标记停已触发（429 / 内存），路不再接受新工作。"""


def set_halt_hook(fn):
    """登记整服务标记停钩子：fn(reason, wait_seconds)。由 server.py 在启动时接入
    （写 halt_reason.json + 进度落盘 + 干净停 exit 86/87）。"""
    global _HALT_HOOK
    _HALT_HOOK = fn


def request_halt(reason, wait_seconds):
    """整服务标记停信号（唯一入口）。未接钩子时只记 ERROR 日志（单测/无宿主场景）。"""
    log.error("[halt] 整服务标记停：reason=%s wait_seconds=%s", reason, wait_seconds)
    fn = _HALT_HOOK
    if fn is not None:
        try:
            fn(reason, wait_seconds)
        except Exception as exc:  # 钩子失败不能吞：记日志，进程仍由宿主看门狗兜底
            log.error("[halt] 钩子执行失败 %s: %s", type(exc).__name__, exc)


_HALT_HOOK = None


def flood_wait_seconds(exc):
    """429 等待时间 T：FloodWaitError.seconds（兼容 .value）或代理 Retry-After；不是 429 返回 None。"""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = type(cur).__name__
        if name == "FloodWaitError":
            v = getattr(cur, "seconds", None)
            if v is None:
                v = getattr(cur, "value", None)
            try:
                return max(0, int(v or 0))
            except (TypeError, ValueError):
                return 0
        text = str(cur)
        if "Retry-After" in text or "retry-after" in text:
            import re
            m = re.search(r"[Rr]etry-[Aa]fter[:=]\s*(\d+)", text)
            if m:
                return int(m.group(1))
        cur = cur.__cause__ or cur.__context__
    return None


def looks_disconnected(exc):
    """异常是否像"连接已断"（触发槽内换人）。按类名/消息判断，不依赖 telethon 类型。"""
    if exc is None:
        return False
    name = type(exc).__name__
    if name in ("ConnectionError", "TelethonConnectionError", "ConnectionResetError",
                "TimeoutConnectionError", "BrokenPipeError", "OSError"):
        return True
    text = str(exc).lower()
    return "connection" in text and ("closed" in text or "reset" in text or "broken" in text)


def detect_proxy():
    """系统代理注册表现探（逻辑不变，从 server.py 迁入）。"""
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


def read_session(path=None):
    """读 session.txt（内容不落日志、不打印）。"""
    with open(path or config.SKILL_SESSION, "r", encoding="utf-8") as f:
        return f.read().strip()


async def default_connect(road):
    """默认造连：opentele2 + TelegramDesktop API + 系统代理。只在 ConnectionFactory._build 调用。"""
    from opentele2.api import API
    from opentele2.tl import TelegramClient as OpenteleClient
    from telethon.sessions import StringSession

    client = OpenteleClient(StringSession(read_session()), api=API.TelegramDesktop,
                            proxy=detect_proxy())
    await client.connect()
    return client


# =====================================================================
# 连接工厂
# =====================================================================
def connect_from_env():
    """测试接缝（E2E/soak）：TGVIEW_CONNECT="module:func" 指定 async (road) -> client 的假造连函数。
    仍经 ConnectionFactory._build 调用（唯一造连处不变），只替换注入的实现；未设置返回 None。"""
    spec = os.environ.get("TGVIEW_CONNECT")
    if not spec or ":" not in spec:
        return None
    mod_name, _, fn = spec.partition(":")
    import importlib
    return getattr(importlib.import_module(mod_name), fn)


class ConnectionFactory:
    """3 具名单例槽；全代码库唯一造连处。

    可注入 connect_fn（默认 default_connect，或环境变量 TGVIEW_CONNECT 测试接缝）与 alert（默认 ERROR 日志），
    供单测 Mock。
    """

    def __init__(self, connect_fn=None, alert=None):
        self._slots = {r: None for r in ROADS}
        self._broken = set()
        self._lock = threading.RLock()
        self._connect = connect_fn or connect_from_env() or default_connect
        self._alert = alert or self._default_alert
        self.halted = set()          # 被保险丝停掉的槽（路状态 → halted）
        self.alerts = []             # 告警留痕（测试 / 面板）
        self.built = 0               # 累计造连次数（含槽内换人）
        self.fuse_tripped = False    # 第 4 保险丝是否触发过

    # ---- 告警 ----
    @staticmethod
    def _default_alert(msg):
        log.error(msg)

    def alert(self, msg):
        """大声告警：ERROR 日志 + 钩子（宿主可接 DSH 通知）。"""
        self.alerts.append(msg)
        try:
            self._alert(msg)
        except Exception:
            pass

    # ---- 查询 ----
    def known(self, road):
        return road in self._slots

    def live_count(self):
        with self._lock:
            return sum(1 for c in self._slots.values() if c is not None)

    def get_client(self, road):
        """取槽内单例（不新建）。未知槽键：保险丝告警 + ValueError，且不建任何连接。"""
        with self._lock:
            if road not in self._slots:
                self.fuse_tripped = True
                self.alert("[fuse] 第 4 连接保险丝：拒绝未知连接槽 %r（全库只允许 imgtxt/video/browse 三槽），"
                           "未新建底层连接" % (road,))
                raise ValueError("unknown connection slot: %r" % (road,))
            return self._slots[road]

    def is_broken(self, road):
        return road in self._broken

    def mark_broken(self, road):
        """标断：下次验连即槽内换人（关旧丢引用 → 同槽建新）。"""
        with self._lock:
            self._broken.add(road)

    def halt(self, road):
        """保险丝动作：只停该槽那一路。"""
        self.halted.add(road)

    # ---- 造连 / 换人 ----
    async def _build(self, road):
        """唯一造连处。同槽已有活连接还来造 = 第 4 连接（bug 绕过）→ 拒绝 + 告警 + 停该路。"""
        with self._lock:
            if road not in self._slots:
                self.fuse_tripped = True
                self.alert("[fuse] 第 4 连接保险丝：拒绝未知连接槽 %r，未新建底层连接" % (road,))
                raise ValueError("unknown connection slot: %r" % (road,))
            if self._slots[road] is not None:
                self.fuse_tripped = True
                self.halted.add(road)
                self.alert("[fuse] 第 4 连接保险丝：槽 %s 已有活连接仍申请再造（同槽重复造新），"
                           "已拒绝并停该槽那一路（roads.%s=halted），其余两路照跑" % (road, road))
                raise RoadHalted("slot %s already holds a live client; fuse tripped" % road)
            if self.live_count() >= len(ROADS):
                self.fuse_tripped = True
                self.alert("[fuse] 第 4 连接保险丝：活连接已达 %d，拒绝再造" % self.live_count())
                raise RoadHalted("live connection cap reached")
        client = await self._connect(road)
        with self._lock:
            self._slots[road] = client
            self.built += 1
            self._broken.discard(road)
        return client

    async def replace(self, road):
        """槽内换人：标断 → 关旧 client、丢引用 → 同一槽建新。一个槽永不活两个。"""
        with self._lock:
            if road not in self._slots:
                raise ValueError("unknown connection slot: %r" % (road,))
            self._broken.add(road)
            old, self._slots[road] = self._slots[road], None
        if old is not None:
            try:
                await asyncio.wait_for(old.disconnect(), 10)
            except Exception as exc:
                log.warning("[factory] 关旧 client 失败（已丢引用）%s: %s", type(exc).__name__, exc)
        client = await self._build(road)
        log.info("[factory] 槽 %s 已换新连接（累计造连 %d 次，活连接 %d）",
                 road, self.built, self.live_count())
        return client

    async def close(self, road):
        with self._lock:
            client, self._slots[road] = self._slots[road], None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 10)
            except Exception:
                pass

    def states(self):
        return {r: ("empty" if c is None else "live") for r, c in self._slots.items()}


# =====================================================================
# 路线程
# =====================================================================
class _JobFuture(concurrent.futures.Future):
    """提交给路的 Future：cancel() 联动路队列——排队中则出队作废，在跑则 cancel 其 asyncio task
    （telethon 取消失效的悬空协程由 job.timeout 兜底回收）。"""

    def __init__(self, road):
        super().__init__()
        self._road = road

    def cancel(self):
        if self.done():
            return False
        self._road._cancel_job(self)       # 排队中出队作废 / 在跑则 cancel task
        if self.running():
            return True
        return super().cancel()


class _Job:
    __slots__ = ("fn", "fut", "timeout", "bg", "on_cancel", "label")

    def __init__(self, fn, fut, timeout, bg, on_cancel, label):
        self.fn = fn
        self.fut = fut
        self.timeout = timeout
        self.bg = bg
        self.on_cancel = on_cancel
        self.label = label


class Road:
    """一条路：线程 + 自有 loop + 队列。job 形如 async def job(client) -> result。"""

    def __init__(self, name, factory, *, backoff=None, sleep=None, gate=None):
        self.name = name
        self.factory = factory
        self.backoff = tuple(backoff or config.RECONNECT_BACKOFF)
        self._sleep = sleep or asyncio.sleep
        self._gate = gate                  # RoadManager 的 cache_stopped 门（None = 不门控）
        self._cond = threading.Condition()
        self._queue = collections.deque()
        self._state = "idle"
        self._state_lock = threading.Lock()
        self._stopping = False
        self._loop = None
        self._thread = None
        self._current = None               # (job, task)
        self._preempting = False
        self._wake = asyncio.Event()
        self.consecutive_429 = 0
        self.halt_requested = False
        self.last_error = ""
        self.reconnects = 0
        self.restarts = 0
        self.jobs_done = 0
        self._backoff_at = 0

    # ---- 状态 ----
    @property
    def state(self):
        with self._state_lock:
            return self._state

    def _set(self, st):
        with self._state_lock:
            if st != self._state:
                log.info("[road:%s] %s → %s", self.name, self._state, st)
            self._state = st

    @property
    def loop(self):
        return self._loop

    @property
    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    def qsize(self):
        with self._cond:
            return len(self._queue)

    # ---- 提交 ----
    def submit(self, fn, *, timeout=None, bg=True, front=False, on_cancel=None, label=""):
        """提交 job；返回 concurrent.futures.Future。front=True 插队：
        若在跑的是后台任务则硬砍（cancel + on_cancel 清 .part），本 job 紧接着执行。"""
        fut = _JobFuture(self)
        job = _Job(fn, fut, timeout, bg, on_cancel, label or getattr(fn, "__name__", "job"))
        with self._cond:
            if self._stopping:
                raise RoadHalted("road %s is stopping" % self.name)
            if front:
                self._queue.appendleft(job)
            else:
                self._queue.append(job)
            self._cond.notify()
        self._wake_up()
        if front:
            self._preempt_bg()
        return fut

    def _cancel_job(self, fut):
        """Future.cancel() 联动：排队中的 job 出队；在跑的 job cancel 其 asyncio task。"""
        with self._cond:
            for j in self._queue:
                if j.fut is fut:
                    self._queue.remove(j)
                    return
        cur = self._current
        if cur is not None and cur[0].fut is fut and not cur[1].done():
            loop = self._loop
            if loop is not None:
                loop.call_soon_threadsafe(cur[1].cancel)

    def _preempt_bg(self):
        """硬砍在跑的后台任务（只在在跑任务是 bg 时）。"""
        cur = self._current
        if cur is None:
            return
        job, task = cur
        if not job.bg or task.done():
            return
        log.warning("[road:%s] 队首插队：硬砍在跑后台任务 %s（未完成 .part 不转正）", self.name, job.label)
        loop = self._loop
        if loop is not None:
            self._preempting = True
            loop.call_soon_threadsafe(task.cancel)

    def cancel_pending(self, bg_only=False, label_prefix=""):
        """清掉尚未开始的排队任务（硬砍/停止时用），返回清理条数。"""
        n = 0
        with self._cond:
            keep = collections.deque()
            for j in self._queue:
                if (not bg_only or j.bg) and (not label_prefix or j.label.startswith(label_prefix)):
                    j.fut.set_exception(RoadPreempted("queued job dropped"))
                    n += 1
                else:
                    keep.append(j)
            self._queue = keep
        return n

    # ---- 生命周期 ----
    def start(self):
        self._stopping = False
        self._thread = threading.Thread(target=self._thread_main, daemon=True,
                                        name="tgv-road-" + self.name)
        self._thread.start()

    def restart(self):
        """路线程崩了由监督者调用：旧 loop 已死，槽内 client 绑在死 loop 上 → 标断换人后重起。"""
        if self.alive:
            return False
        self.restarts += 1
        log.error("[road:%s] 路线程已死，监督重启（槽内换人 + 退避重连，队列续跑）", self.name)
        self.factory.mark_broken(self.name)
        old_loop = self._loop
        self._loop = None
        self._current = None
        if old_loop is not None and not old_loop.is_closed():
            try:
                old_loop.close()
            except Exception:
                pass
        self.start()
        return True

    def stop(self, timeout=10):
        self._stopping = True
        with self._cond:
            self._cond.notify_all()
        loop = self._loop
        if loop is not None and self.alive:
            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._stop_in_loop()))
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout)

    async def _stop_in_loop(self):
        cur = self._current
        if cur is not None and not cur[1].done():
            cur[1].cancel()      # _run_job 对外部取消上抛 → _main 退出 → 线程收尾关连接
        self._loop.stop()

    # ---- 线程体 ----
    def _thread_main(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._wake = asyncio.Event()     # Event 绑定首次 wait 的 loop：线程重启必须重建
        try:
            # run_forever + 完成回调停 loop：job 内 loop.stop()（线程级崩溃注入）或正常退出都能干净收尾
            main_task = asyncio.ensure_future(self._main())
            main_task.add_done_callback(lambda _t: loop.stop())
            loop.run_forever()
            if main_task.done() and not main_task.cancelled():
                main_task.exception()   # 取出异常避免 "never retrieved"（异常已在 _main 内记录）
        except asyncio.CancelledError:
            pass                                   # 停机 / 收尾：_main 被取消属正常
        except Exception as exc:
            log.error("[road:%s] 路线程异常退出 %s: %s", self.name, type(exc).__name__, exc)
        finally:
            self._current = None
            self._stopping = True              # 收尾期的 cancel 必须让 _main 退出（不能被当作任务级取消消化）
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                # 连接关闭统一在线程收尾（loop 停止后仍可跑一次）：一槽永不留僵尸 client
                loop.run_until_complete(self.factory.close(self.name))
            except Exception as exc:
                log.warning("[road:%s] 收尾清理 %s: %s", self.name, type(exc).__name__, exc)
            try:
                loop.close()
            except Exception:
                pass

    async def _main(self):
        # 启动即建连（各槽启动各建一次、终身持有）；启动期尝试不计入"重连"统计
        try:
            await self._ensure_conn()
        except StopIteration:
            return
        self.reconnects = 0
        while not self._stopping:
            self._ensure_supervisor()
            if self.name in self.factory.halted:
                self._set("halted")
            job = await self._next_job()
            if job is None:
                return
            if self.name in self.factory.halted:
                job.fut.set_exception(RoadHalted("road %s halted by fuse" % self.name))
                continue
            if self.halt_requested:
                job.fut.set_exception(ServiceHaltRequested("service halt requested"))
                continue
            try:
                client = await self._ensure_conn()
            except StopIteration:
                job.fut.set_exception(RoadUnavailable("road stopping"))
                return
            if client is None:
                job.fut.set_exception(RoadUnavailable("road %s has no connection" % self.name))
                continue
            await self._run_job(job, client)

    async def _run_job(self, job, client):
        self._set("working")
        self._preempting = False
        try:
            coro = job.fn(client)
            if not asyncio.iscoroutine(coro) and not asyncio.isfuture(coro):
                raise TypeError("road job %s must return a coroutine, got %r" % (job.label, type(coro)))
            task = asyncio.ensure_future(coro)
        except Exception as exc:           # job 函数本身同步抛错 / 返回非协程：不能打死路线程
            self._handle_job_error(job, client, exc)
            self._set("idle")
            return
        self._current = (job, task)
        try:
            if job.timeout:
                result = await asyncio.wait_for(task, job.timeout)
            else:
                result = await task
        except asyncio.CancelledError:
            # 三种来源：插队硬砍（_preempting）/ 单任务取消（future.cancel 联动）/ 停机（_stopping）。
            # 前两者就地消化继续服务；只有停机才上抛让 _main 退出。
            if self._stopping:
                if not job.fut.done():
                    job.fut.set_exception(RoadUnavailable("road %s cancelled" % self.name))
                self._current = None
                raise
            preempted = self._preempting
            self._preempting = False
            self._safe_on_cancel(job)
            if not job.fut.done():
                job.fut.set_exception(RoadPreempted("preempted by front insert" if preempted
                                                    else "job cancelled by caller"))
            self._set("idle")
        except asyncio.TimeoutError:
            task.cancel()
            self._safe_on_cancel(job)
            job.fut.set_exception(TimeoutError("road job %s timed out after %ss" % (job.label, job.timeout)))
            self._set("idle")
        except Exception as exc:
            self._handle_job_error(job, client, exc)
        else:
            job.fut.set_result(result)
            self.jobs_done += 1
            self._note_success()
            self._set("idle")
        finally:
            self._current = None

    def _safe_on_cancel(self, job):
        if job.on_cancel is None:
            return
        try:
            r = job.on_cancel()
            if asyncio.iscoroutine(r):
                asyncio.ensure_future(r)
        except Exception as exc:
            log.error("[road:%s] on_cancel 失败 %s: %s", self.name, type(exc).__name__, exc)

    def _handle_job_error(self, job, client, exc):
        wait = flood_wait_seconds(exc)
        if wait is not None:
            self._note_429(wait)
            job.fut.set_exception(exc)
            self._set("circuit_open")
            return
        self._note_success()
        connected = False
        try:
            connected = client.is_connected()
        except Exception:
            pass
        if not connected or looks_disconnected(exc) or self.factory.is_broken(self.name):
            log.warning("[road:%s] 连接异常，槽内换人重连：%s: %s", self.name, type(exc).__name__, str(exc)[:120])
            self.factory.mark_broken(self.name)
            self._set("waiting_conn")
        job.fut.set_exception(exc)

    # ---- 429 ----
    def _note_429(self, wait):
        self.consecutive_429 += 1
        n = self.consecutive_429
        limit = config.WATCHDOG_429_MAX_CONSECUTIVE
        frozen = config.RECONNECT_BACKOFF
        # 整服务停的 T：FloodWait/Retry-After 给了就取；都没给按冻结退避序列取值（封顶 60s）
        t = wait if wait and wait > 0 else frozen[min(n - 1, len(frozen) - 1)]
        if n >= limit:
            log.error("[road:%s] 连续 %d 次 429（阈值 %d）→ 整服务标记停，T=%ss", self.name, n, limit, t)
            self.halt_requested = True
            request_halt("rate_limit_429", t)
            return
        # 未达阈值：该路短暂退避（circuit_open），退避时长按本路退避序列（生产=冻结序列）
        self._backoff_at = self.backoff[min(n - 1, len(self.backoff) - 1)]
        log.warning("[road:%s] 连续 %d/%d 次 429 → 短暂退避 %ss（circuit_open）",
                    self.name, n, limit, self._backoff_at)

    def _note_success(self):
        self.consecutive_429 = 0

    # ---- 队列 / 门控 ----
    async def _next_job(self):
        """取下一个可执行 job：bg 任务受 cache_stopped 门控（停止时跳过 bg 取手动任务）；
        退避窗口（circuit_open）内等待；停机返回 None。"""
        while not self._stopping:
            if self._backoff_at > 0:
                try:
                    await self._sleep(self._backoff_at)
                finally:
                    self._backoff_at = 0
                if self._stopping:
                    return None
            with self._cond:
                pick = None
                for j in self._queue:
                    if j.bg and self._gate is not None and self._gate():
                        continue
                    pick = j
                    break
                if pick is not None:
                    self._queue.remove(pick)
                    return pick
            # 队列空或全是被门控的 bg 任务：等新任务 / 门开（事件唤醒，不轮询）
            if self._state not in ("halted",):
                self._set("idle")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), 0.5)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                return None
        return None

    def _wake_up(self):
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._wake.set)
            except RuntimeError:
                pass

    def _ensure_supervisor(self):
        fn = getattr(self, "_supervisor_check", None)
        if fn is not None:
            try:
                fn()
            except Exception:
                pass

    # ---- 连接 ----
    async def _ensure_conn(self):
        """干活前验连：已连接且槽未标断 → 直接用；否则槽内换人 + 退避重连（5→10→30→60s 封顶）。"""
        failures = 0
        while not self._stopping:
            if self.name in self.factory.halted:
                self._set("halted")
                return None
            client = self.factory.get_client(self.name)
            ok = False
            if client is not None and not self.factory.is_broken(self.name):
                try:
                    ok = bool(client.is_connected())
                except Exception:
                    ok = False
            if ok:
                if failures:
                    log.info("[road:%s] 重连成功（失败 %d 次后）", self.name, failures)
                return client
            self._set("waiting_conn")
            try:
                await asyncio.wait_for(self.factory.replace(self.name), CONNECT_TIMEOUT_S)
                self.reconnects += 1
                continue  # 回到顶部复验（旧 client 已丢引用，新 client 在同槽）
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                delay = self.backoff[min(failures - 1, len(self.backoff) - 1)]
                log.warning("[road:%s] 重连失败（%s: %s），%.0fs 后重试", self.name,
                            type(exc).__name__, str(exc)[:80], delay)
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                await self._sleep(delay)
        raise StopIteration()


# =====================================================================
# 路代理（executor 注入用：按路取到的"客户端"）
# =====================================================================
class RoadProxy:
    """client_factory(road) 的返回物：不握连接，把每次调用 marshal 到该路的 loop 上执行。
    executor 的 `client.download_media(...)` / `client.get_messages(...)` / `client(Request)` 原样可用；
    被插队硬砍时抛 RoadPreempted（普通异常，不走 CancelledError，避免 lane 误判为外部取消）。"""

    def __init__(self, road_name, manager):
        self.road = road_name
        self._manager = manager

    def __call__(self, request, *args, **kwargs):
        return self._submit(lambda c: c(request, *args, **kwargs))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def _method(*args, **kwargs):
            return self._submit(lambda c: getattr(c, name)(*args, **kwargs), label=name)
        _method.__name__ = name
        return _method

    def is_connected(self):
        """同步探活：该路当前是否有活连接（executor 不用，留给诊断）。"""
        return self._manager.is_connected(self.road)

    def _submit(self, fn, label=""):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        def _done(cf):
            if fut.done():
                return
            try:
                fut.set_result(cf.result())
            except concurrent.futures.CancelledError:
                fut.set_exception(RoadPreempted("road %s job %s was preempted" % (self.road, label)))
            except Exception as exc:
                fut.set_exception(exc)

        def _cancel():
            cf.cancel()          # 排队中出队 / 在跑 cancel task（悬空协程再由 RPC_TIMEOUT_S 兜底）

        cf = self._manager.submit(self.road, fn, bg=True, label=label or "proxy",
                                  timeout=RPC_TIMEOUT_S)
        fut.add_done_callback(lambda f: _cancel() if f.cancelled() else None)
        cf.add_done_callback(lambda c: loop.call_soon_threadsafe(_done, c))
        return fut


# =====================================================================
# 路管理器（调度 / 监督线程，不握连接）
# =====================================================================
class RoadManager:
    """持 3 条路 + 工厂；看门线程监督路线程（互守）；cache_stopped 门控后台缓存任务。"""

    WATCH_TICK_S = 2.0

    def __init__(self, factory=None, backoff=None, sleep=None):
        self.factory = factory or ConnectionFactory()
        self.cache_stopped = False
        self._gate_lock = threading.Lock()
        self.roads = {r: Road(r, self.factory, backoff=backoff, sleep=sleep,
                              gate=(lambda n=r: self._bg_gated(n)))
                      for r in ROADS}
        self._watch = None
        self._stopping = False
        self._aux_loop = None
        self._aux_thread = None
        self._reg_lock = threading.Lock()
        self._video_registered = set()
        self._reg_order = collections.deque()
        # 执行器私有 loop（不握连接）随管理器构造即建：app.py 导入期 EXECUTOR = QueueExecutor(loop=ROADS.aux_loop)
        # 就要拿到有效 loop，不能等 start()。_start_aux_loop 幂等，start() 再调是 no-op。
        self._start_aux_loop()

    # ---- 门控（只拦两条缓存路 imgtxt / video 的后台任务；浏览路不受 /queue stop 影响） ----
    def _bg_gated(self, road):
        if road not in ("imgtxt", "video"):
            return False
        with self._gate_lock:
            return self.cache_stopped

    def set_cache_stopped(self, flag):
        with self._gate_lock:
            self.cache_stopped = bool(flag)
        for r in self.roads.values():
            with r._cond:
                r._cond.notify_all()
            r._wake_up()
        log.info("[roads] cache_stopped=%s（只拦两条缓存路的后台任务，手动/播放/浏览照走）", flag)

    # ---- 生命周期 ----
    def start(self):
        for r in self.roads.values():
            r._supervisor_check = self.ensure_watchdog
            r.start()
        self.ensure_watchdog()
        self._start_aux_loop()
        log.info("[roads] 三路已启动：%s", ", ".join(ROADS))

    def stop(self, timeout=10):
        self._stopping = True
        for r in self.roads.values():
            r.stop(timeout)
        if self._watch is not None:
            self._watch.join(2)
        loop = self._aux_loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._aux_thread is not None:
            self._aux_thread.join(2)

    def ensure_watchdog(self):
        """互守：看门线程死了由任一路线程拉起。"""
        if self._stopping:
            return
        w = self._watch
        if w is None or not w.is_alive():
            self._watch = threading.Thread(target=self._watch_loop, daemon=True, name="tgv-roadwatch")
            self._watch.start()

    def _watch_loop(self):
        while not self._stopping:
            time.sleep(self.WATCH_TICK_S)
            for r in self.roads.values():
                if self._stopping:
                    return
                if not r.alive:
                    try:
                        r.restart()
                    except Exception as exc:
                        log.error("[roads] 重启路 %s 失败 %s: %s", r.name, type(exc).__name__, exc)

    # ---- 执行器用私有 loop（不握连接） ----
    def _start_aux_loop(self):
        if self._aux_loop is not None:
            return
        loop = asyncio.new_event_loop()
        self._aux_loop = loop
        self._aux_thread = threading.Thread(target=loop.run_forever, daemon=True, name="tgv-exec-loop")
        self._aux_thread.start()

    @property
    def aux_loop(self):
        return self._aux_loop

    def loop(self, road):
        return self.roads[road].loop

    # ---- 提交 ----
    def submit(self, road, fn, *, timeout=None, bg=True, front=False, on_cancel=None, label=""):
        if road not in self.roads:
            self.factory.get_client(road)  # 未知槽键：走工厂保险丝（告警 + ValueError，不建连）
            raise ValueError("unknown road %r" % (road,))
        return self.roads[road].submit(fn, timeout=timeout, bg=bg, front=front,
                                       on_cancel=on_cancel, label=label)

    def call_sync(self, road, fn, timeout=None, **kw):
        """HTTP 线程用：提交并同步等结果（超时抛 TimeoutError）。"""
        fut = self.submit(road, fn, timeout=timeout, **kw)
        if timeout is None:
            return fut.result()
        return fut.result(timeout)

    def proxy(self, road):
        return RoadProxy(road, self)

    # ---- 图片文本路扫描发现视频 → 登记进视频路队列（REQ-7-1-4） ----
    def register_video(self, cid, mid, make_job, on_cancel=None):
        """登记不下载：视频路按自己的节奏消费（bg=True 受 stop 门控）。
        同 (cid, mid) 只登记一次（图片扫描与显式视频预抓可能同时发现）；登记表有界。"""
        key = (int(cid), int(mid))
        with self._reg_lock:
            if key in self._video_registered:
                return False
            self._video_registered.add(key)
            self._reg_order.append(key)
            while len(self._reg_order) > config.SKIP_CAP:
                self._video_registered.discard(self._reg_order.popleft())
        self.submit("video", make_job, bg=True, label="pfvid-%s-%s" % key, on_cancel=on_cancel)
        return True

    def video_registered(self, cid, mid):
        with self._reg_lock:
            return (int(cid), int(mid)) in self._video_registered

    def is_connected(self, road):
        try:
            c = self.factory.get_client(road)
            return c is not None and bool(c.is_connected())
        except Exception:
            return False

    # ---- 面板 ----
    def states(self):
        out = {}
        for name, r in self.roads.items():
            if name in self.factory.halted:
                out[name] = "halted"
            else:
                out[name] = r.state
        return out

    def info(self):
        return {"roads": self.states(),
                "cache_stopped": self.cache_stopped,
                "connections": {"live": self.factory.live_count(), "built": self.factory.built,
                                "fuse_tripped": self.factory.fuse_tripped},
                "queues": {n: r.qsize() for n, r in self.roads.items()},
                "reconnects": {n: r.reconnects for n, r in self.roads.items()},
                "consecutive_429": {n: r.consecutive_429 for n, r in self.roads.items()}}


# =====================================================================
# 浏览路（REQ-7-1-3）：查新 → 取新 → 合并本地 → 返回（rows, stale）
# =====================================================================
class BrowseResult:
    """浏览路内部结果：rows 恒为消息行列表；stale=True 表示查新失败/超时，返回的是本地镜像。
    app.py 把 stale 映射为响应头 X-Tgview-Stale: 1，body 仍为纯 JSON 数组。"""

    __slots__ = ("rows", "stale", "error")

    def __init__(self, rows, stale=False, error=""):
        self.rows = rows
        self.stale = bool(stale)
        self.error = error

    def __iter__(self):
        return iter((self.rows, self.stale))

    def __repr__(self):
        return "BrowseResult(rows=%d, stale=%s, error=%r)" % (len(self.rows), self.stale, self.error)


def merge_message_rows(old_rows, new_rows, cap=3000):
    """镜像合并：按 id 去重（新行覆盖旧行，但新行缺引用时保留旧引用）、按 id 升序、截尾 cap。
    幂等：同样新行合并两次结果不变。"""
    old = {r["id"]: dict(r) for r in (old_rows or [])}
    for r in new_rows or []:
        nr = dict(r)
        orow = old.get(nr["id"])
        if orow and not nr.get("quote") and orow.get("quote"):
            nr["quote"] = orow["quote"]
        old[nr["id"]] = nr
    return [old[k] for k in sorted(old)][-cap:]


def select_page(rows, limit, before=None):
    """UI 要的那一页：before 给定取更早的 limit 条；否则取最新 limit 条。空镜像 → []。"""
    rows = list(rows or [])
    if before:
        try:
            b = int(before)
            rows = [r for r in rows if r["id"] < b]
        except (TypeError, ValueError):
            pass
    return rows[-limit:] if limit and limit > 0 else rows


def browse_check(manager, fetch_new, fallback, *, timeout=None, label="browse"):
    """浏览路统一入口：fetch_new(client) 经浏览路队列执行（在途=1 严格排队；超时 = 查新失败）。
    成功 → (结果, False)；失败/超时/路不可用 → (fallback(), True)。fallback 由调用方给本地镜像。
    绝不抛 failed 哨兵：零缓存的 fallback 返回 []。"""
    t = config.STALE_CHECK_TIMEOUT_S if timeout is None else timeout
    try:
        res = manager.call_sync("browse", fetch_new, timeout=t, bg=False, label=label)
        return res, False
    except Exception as exc:
        log.info("[browse] 查新失败（%s: %s）→ 回落本地镜像 + stale", type(exc).__name__, str(exc)[:100])
        return fallback(), True


def browse_messages(manager, cid, mkey, *, limit, before=None, fetch_new, row_of,
                    mirror_load, mirror_save, timeout=None):
    """/messages 的浏览路逻辑。

    fetch_new(client) → (msgs, quotes) 或 msgs；row_of(msg, quote) → 行。
    本地镜像优先兜底：查新成功则合并写回镜像并返回合并后的那一页；失败返回本地那一页 + stale。
    """
    def _local():
        return select_page((mirror_load(cid).get("msgs") or {}).get(mkey) or [], limit, before)

    def _job(client):
        async def _run():
            got = await fetch_new(client)
            if isinstance(got, tuple):
                msgs, quotes = got
            else:
                msgs, quotes = list(got), [None] * len(got)
            return [row_of(m, q) for m, q in zip(msgs, quotes)]
        return _run()

    rows, stale = browse_check(manager, _job, _local, timeout=timeout, label="messages-%s" % mkey)
    if not stale:
        mir = mirror_load(cid)
        store = mir.setdefault("msgs", {}) if isinstance(mir, dict) else {}
        store[mkey] = merge_message_rows(store.get(mkey) or [], rows)
        mir["msgs"] = store
        mirror_save(cid, mir)
        rows = select_page(store[mkey], limit, before)
    return BrowseResult(rows, stale)
