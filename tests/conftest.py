# -*- coding: utf-8 -*-
"""tests/conftest.py — E2E/soak 公共装置（REQ-7-1-11）。

- tg_cache：临时缓存目录（TGVIEW_CACHE 隔离，绝不碰 D:\\dsh-tgview-cache）
- tg_service：真实 `tgview_api/server.py` 子进程（uvicorn + 三路栈），Telegram 经 TGVIEW_CONNECT=_fake_tg:connect
  假世界注入、临时端口（TGVIEW_PORT）、完验走 TGVIEW_VERIFY=lenient；yield Service(base_url, pid, cache)。
  服务起停、假世界 RPC 记录（fake_calls.jsonl）、kill -9 / 重启都经 Service 方法做。
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TGVIEW_DIR = os.path.join(ROOT, "tgview_api")
E2E_DIR = os.path.join(ROOT, "tests", "e2e")
PY = sys.executable


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Service:
    def __init__(self, cache, port, extra_env=None):
        self.cache = cache
        self.port = port
        self.base = "http://127.0.0.1:%d" % port
        self.proc = None
        self.extra_env = extra_env or {}
        self.starts = 0

    # ---- 生命周期 ----
    def start(self, wait=True):
        env = {**os.environ, "TGVIEW_CACHE": self.cache, "TGVIEW_PORT": str(self.port),
               "TGVIEW_CONNECT": "_fake_tg:connect", "TGVIEW_VERIFY": "lenient",
               "PYTHONPATH": E2E_DIR + os.pathsep + TGVIEW_DIR + os.pathsep + os.environ.get("PYTHONPATH", ""),
               "PYTHONIOENCODING": "utf-8", **self.extra_env}
        self.proc = subprocess.Popen([PY, os.path.join(TGVIEW_DIR, "server.py")], env=env, cwd=ROOT,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.starts += 1
        if wait:
            self.wait_healthy()
        return self

    def wait_healthy(self, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.alive():
                return True
            if self.proc.poll() is not None:
                raise RuntimeError("service exited early: %s" % self.proc.returncode)
            time.sleep(0.2)
        raise RuntimeError("service not healthy in %ss" % timeout)

    def alive(self):
        try:
            with urllib.request.urlopen(self.base + "/banned", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def stop(self, timeout=10):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return self.proc.returncode if self.proc else None

    def kill9(self):
        """模拟 kill -9：强杀，不给任何收尾机会。"""
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        return self.proc.returncode

    # ---- HTTP ----
    def get(self, path, **kw):
        with urllib.request.urlopen(self.base + path, timeout=kw.pop("timeout", 30)) as r:
            return r.status, json.loads(r.read().decode("utf-8")), dict(r.headers)

    def get_raw(self, path, timeout=60):
        with urllib.request.urlopen(self.base + path, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")

    # ---- 假世界观测 ----
    def calls(self, name=None):
        p = os.path.join(self.cache, "fake_calls.jsonl")
        if not os.path.exists(p):
            return []
        rows = [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
        return [r for r in rows if name is None or r.get("name") == name]

    def commit_bytes(self):
        """子进程 commit（Windows PagefileUsage / 其他平台私有字节）。"""
        try:
            import psutil
            m = psutil.Process(self.proc.pid).memory_info()
            return int(getattr(m, "private", 0) or m.vms)
        except Exception:
            return 0

    def pid_file(self):
        try:
            return int(open(os.path.join(self.cache, "server.pid")).read().strip())
        except Exception:
            return None


@pytest.fixture
def tg_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    return str(cache)


@pytest.fixture
def tg_service(tg_cache):
    # E2E/soak 快跑：TGVIEW_FAST_PACE=1 关人肉节奏（app.py 据此把 pace 归零）；不碰生产默认。
    svc = Service(tg_cache, free_port(), extra_env={"TGVIEW_FAST_PACE": "1"})
    svc.start()
    yield svc
    svc.stop()
