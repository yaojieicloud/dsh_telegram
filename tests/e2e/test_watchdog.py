# -*- coding: utf-8 -*-
"""test_watchdog.py — 看门狗 E2E（REQ-7-1-8 §4；@pytest.mark.e2e）。

用 node 驾驭器（_watchdog_harness.mjs）加载真实 index.js，假 ctx 捕获中文通知，假服务（node 代替 python）
按 control.json 以指定退出码退出并写 halt_reason.json；缓存目录为临时目录。

覆盖：
  1) 无标记崩溃 kill ×4 → 前 3 次杀干净拉起、第 4 次停手 + 告警，watchdog-state=halted
  2) PID 复用不误杀：server.pid 指向无关进程时不杀它，服务照常拉起
  3) exit 86 标记停：T+余量前不拉起、之后自动拉起一次；中文通知含「TG/代理限流：连续 10 次 429」
  4) 429 封顶：30min 内第 2 次 exit 86 → 不再拉、停手 + 告警
  5) exit 87 内存标记停：观察窗口内绝不拉起，告警含「重新启动服务」；人工重启入口可拉起
  6) 健康进程：看门狗不动作（watchdog-state=ok，不重复拉起）

运行：C:\\Users\\Yaojie\\anaconda3\\python.exe -m pytest -m e2e tests/e2e/test_watchdog.py
"""
import json
import os
import shutil
import subprocess
import time
import uuid

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
HARNESS = os.path.join(HERE, "_watchdog_harness.mjs")
NODE = shutil.which("node") or "node"

pytestmark = pytest.mark.e2e


def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _kill_pid_file(cache):
    try:
        pid = int(open(os.path.join(cache, "server.pid")).read().strip())
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True, timeout=15)
    except Exception:
        pass


def run_harness(scenario):
    cache = os.path.join(os.environ.get("TEMP", "/tmp"), "tgv-wd-%s" % uuid.uuid4().hex[:8])
    os.makedirs(cache, exist_ok=True)
    port = _free_port()
    try:
        r = subprocess.run([NODE, HARNESS, scenario, cache, str(port)], capture_output=True, text=True,
                           timeout=120, encoding="utf-8", errors="replace", cwd=ROOT, env={**os.environ, "IDX": (ROOT + "\\index.js").replace("\\\\", "/")})
        line = [l for l in r.stdout.splitlines() if l.startswith("RESULT ")]
        assert line, "harness 无结果输出：\n%s\n%s" % (r.stdout[-800:], r.stderr[-800:])
        res = json.loads(line[-1][len("RESULT "):])
        # 清理：杀掉残留假服务（看门狗 detached 拉起的）
        try:
            pid = int(open(os.path.join(cache, "server.pid")).read().strip())
            subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True, timeout=15)
        except Exception:
            pass
        return res
    finally:
        time.sleep(0.3)
        _kill_pid_file(cache)
        shutil.rmtree(cache, ignore_errors=True)


def test_e2e_watchdog_healthy_no_action():
    res = run_harness("healthy")
    assert res["spawns"] == 1 and res["state"] == "ok", res


def test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts():
    res = run_harness("crash4")
    notes = res["notes"]
    assert notes.get("respawn1") and notes.get("respawn2") and notes.get("respawn3"), "前 3 次杀干净后拉起：%s" % res
    assert res["spawns"] == 4, "共拉起 3 次（1 首启 + 3 重拉 = 4 次 spawn）：%s" % res
    assert res["halted"] is True and res["state"] == "halted"
    assert "第 4 次" in notes.get("lastMsg", "") and "停手" in notes.get("lastMsg", ""), res["notifications"]
    assert any("logger" in n["channels"] for n in res["notifications"]), "中文通知至少一条通道亮（logger）"


def test_e2e_watchdog_pid_reuse_no_wrong_kill():
    res = run_harness("pidreuse")
    assert res["notes"].get("respawned") is True and res["spawns"] == 2, res
    assert res["notes"].get("skipped") is True, "无关进程（PID 复用）不得被杀：%s" % res
    assert res["notes"].get("harnessAlive") is True


def test_e2e_watchdog_exit86_waits_T_plus_margin_then_relaunches_once_with_chinese_notice():
    res = run_harness("rate429")
    notes = res["notes"]
    assert notes.get("beforeT") == 1, "T+余量（1+5s）前不得拉起：%s" % res
    assert notes.get("respawned") is True, "T+余量后自动拉起一次：%s" % res
    assert "TG/代理限流：连续 10 次 429" in notes.get("msg", ""), res["notifications"]
    assert "需等约 1 秒" in notes.get("msg", "")
    assert any("logger" in n["channels"] for n in res["notifications"])


def test_e2e_watchdog_second_429_in_window_halts():
    res = run_harness("rate429")
    assert res["halted"] is True and res["state"] == "halted", res
    assert res["spawns"] == 2, "第 2 次 429 停后不再拉：%s" % res
    assert "不再自动拉起" in res["notes"].get("msg2", ""), res["notifications"]


def test_e2e_watchdog_exit87_keeps_stopped_alerts_and_manual_restart_works():
    res = run_harness("memory")
    assert res["spawns"] == 1 and res["halted"] is True and res["state"] == "halted", "内存停：绝不自动拉起 %s" % res
    assert "重新启动服务" in res["notes"].get("msg", "") and "内存" in res["notes"].get("msg", "")
    assert res["notes"].get("restarted") == "spawned" and res["notes"].get("respawned") is True, "人工重启入口可拉起"


def test_service_halt_facility_writes_marker_sets_exit_code_and_requests_shutdown(tmp_path, monkeypatch):
    """服务端标记停设施（app.py）：429 → halt_reason.json{rate_limit_429,T,ts} + pending=86 + 请 uvicorn 干净停；
    幂等；server.pid 纯整数；新进程启动清旧标记。"""
    import importlib
    import sys
    monkeypatch.setenv("TGVIEW_CACHE", str(tmp_path))
    sys.path.insert(0, os.path.join(ROOT, "tgview_api"))
    import config
    importlib.reload(config)
    sys.modules.pop("app", None)
    app = importlib.import_module("app")
    try:
        called = []
        app.HALT["shutdown"] = lambda: called.append(True)
        assert app.halt_hook("rate_limit_429", 37) == config.EXIT_RATE_LIMIT_429
        d = json.load(open(os.path.join(tmp_path, "halt_reason.json"), encoding="utf-8"))
        assert d["reason"] == "rate_limit_429" and d["wait_seconds"] == 37 and abs(d["ts"] - time.time()) < 5
        assert app.HALT["pending"] == 86 and called == [True]
        assert app.halt_hook("memory_limit", 0) == 86, "幂等：第二次不覆盖"
        assert app.read_halt_reason()["reason"] == "rate_limit_429"
        app.HALT["pending"] = None
        assert app.halt_hook("memory_limit", 0) == config.EXIT_MEMORY_LIMIT == 87
        pid = app.write_pid()
        raw = open(os.path.join(tmp_path, "server.pid")).read()
        assert raw == str(pid) and raw.isdigit(), "server.pid 纯整数"
        app.remove_pid()
        app.clear_halt_reason()
        assert not os.path.exists(os.path.join(tmp_path, "halt_reason.json"))
    finally:
        app.HALT["pending"] = None
        app.ROADS.stop()
        app.EXECUTOR.close()
        monkeypatch.delenv("TGVIEW_CACHE")
        importlib.reload(config)


def test_unit_split_log_renames_when_over_limit(tmp_path):
    # 直接用 node 调 splitServerLog：超过上限 rename、保留 ≤3 份、活动文件重新出现
    script = (
        'import { pathToFileURL } from "node:url";'
        'const { splitServerLog } = await import(pathToFileURL(process.env.IDX).href);'
        'import { writeFileSync, readdirSync } from "node:fs";'
        'const d = process.argv[1];'
        'for (let i = 0; i < 5; i++) { writeFileSync(d + "/server-auto.log", "x".repeat(2000)); splitServerLog(d, 1000, 3); }'
        'const b = readdirSync(d).filter((n) => n.startsWith("server-auto.log.")).length;'
        'console.log(JSON.stringify({ backups: b, active: readdirSync(d).includes("server-auto.log") }));'
    )
    r = subprocess.run([NODE, "--input-type=module", "-e", script, str(tmp_path)], capture_output=True, text=True,
                       timeout=30, env={**os.environ, "IDX": os.path.join(ROOT, "index.js")})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    # 切分 = rename 旧文件（活动文件此刻不存在，拉起时以 'a' 新建），备份保留 ≤3
    assert out["backups"] == 3 and out["active"] is False, out
