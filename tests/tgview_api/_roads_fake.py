# -*- coding: utf-8 -*-
"""_roads_fake.py — 路框架单测公共假件（非测试文件）。

FakeClient：duck-typing 的 telethon 客户端（is_connected / disconnect / 可注入行为）。
make_connect：造连函数工厂，记录每次造连并断言「同槽造新时槽内必为空」（一槽永不活两个）。
"""
import asyncio
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tgview_api"))


class FakeClient:
    def __init__(self, tag):
        self.tag = tag
        self.connected = True
        self.disconns = 0
        self.loop = asyncio.get_running_loop()
        self.thread_id = threading.get_ident()

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.disconns += 1
        self.connected = False

    async def where(self):
        """返回 (tag, 线程 id, 运行 loop)：断言代理调用跑在所属路的 loop 上。"""
        return (self.tag, threading.get_ident(), asyncio.get_running_loop())

    async def __call__(self, request, *a, **k):
        return ("resp", request)


def make_connect(fail_times=0, fail_exc=None):
    """返回 (connect_fn, built)；built 按造连顺序记 FakeClient。"""
    built = []
    state = {"fails": fail_times, "factory": None}

    async def connect(road):
        if state["factory"] is not None:
            slot = state["factory"]._slots[road]
            assert slot is None, "同槽重复造新：槽 %s 仍有活连接 %r" % (road, slot)
        if state["fails"] > 0:
            state["fails"] -= 1
            raise fail_exc or ConnectionError("proxy down")
        c = FakeClient("%s-%d" % (road, len(built)))
        built.append(c)
        return c

    connect.built = built
    connect.state = state
    return connect, built


class FloodWaitError(Exception):
    def __init__(self, seconds=0):
        super().__init__("A wait of %d seconds is required" % seconds)
        self.seconds = seconds


def wait_until(cond, timeout=10.0, poll=0.02, what="condition"):
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(poll)
    raise AssertionError("timeout %.1fs waiting: %s" % (timeout, what))
