# -*- coding: utf-8 -*-
"""REQ-7 看门狗降级 E2E 验收用例（@pytest.mark.e2e，收集阶段绿——不起服务、不 import 未实现模块）。

测试对象：真实仓库根目录的 index.js（Node ESM），不 mock 其源码逻辑本身。
方法（仅测试会话后续执行时运行；开发实现完成前运行会红，属预期）：
- 在 pytest tmp_path 中写一个 dummy Python 服务脚本（监听 127.0.0.1 随机空闲端口、写 server.pid、
  记录每次被拉起的 PID 到 spawns.txt），绝不碰 35999 端口与 D:\\dsh-tgview-cache。
  dummy 支持「标记停」剧本（dummy_halt.json）：按剧本原子写 halt_reason.json（§3.3 冻结 schema）并以
  exit 86（429）/ exit 87（内存）退出，用于 D5/D7 标记退出分支。
- 用 Node 子进程加载 index.js 的 apply(ctx, config)，用 node:test 的 mock.timers 加速定时器
  （虚拟时钟按固定片推进，延时断言以虚拟秒计），通过真实子进程存活/端口状态与拉起账本验证行为。
- 「告警」载体：采集 ctx.logger 各级日志 + ctx.im 通知通道（契约：中文通知走 DSH logger + im），
  断言至少出现显式告警信号。

覆盖（阿垚缺口拍板 D5/D7 + 设计 §3.5 看门狗 / §4 不变量 4、7）：
- 无标记崩溃：kill ×4 → 拉起 ×3 → 第 4 次死停手 + 告警（watchdog halted）
- exit 86：等 T + WATCHDOG_429_RETRY_MARGIN_S(=5) 自动拉一次；30min 内第 2 次 429 停 → 不再拉 + 告警
- exit 87：保持停、绝不自动拉 + 可见告警（含启动方式）
- 陈旧 halt_reason.json：不误判（服务正常拉起、健康期间不动作）

安全收尾：所有由 dummy 拉起的临时子进程在 finally 中按「cmdline 必须包含 dummy_tgview.py」校验后清理，
绝不盲杀未知 PID。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

REPO_ROOT = Path(__file__).resolve().parents[2]
INDEX_JS = REPO_ROOT / "index.js"

HALT_WAIT_T = 30                  # 注入 halt_reason.wait_seconds = T
WATCHDOG_429_RETRY_MARGIN_S = 5   # §3.8 冻结余量
VIRT_SLICE_MS = 5000              # 虚拟时钟推进片（延时断言容差 = 1 片）
VIRT_TOTAL_MS = 12 * 60 * 1000    # 每个标记剧本总观察虚拟时长 12 分钟（< 30min 窗口，覆盖封顶判定）


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


DUMMY_PY = r'''
import http.server, json, os, signal, sys, threading, time

cache = os.environ["TGVIEW_CACHE"]

# ---- 标记停剧本（dummy_halt.json）：{"mode": exit86_once|exit86_twice|exit87, "wait_seconds": T} ----
halt_file = os.path.join(cache, "dummy_halt.json")
halt = None
try:
    with open(halt_file, encoding="utf-8") as f:
        halt = json.loads(f.read())
except Exception:
    halt = None

with open(os.path.join(cache, "spawns.txt"), "a", encoding="utf-8") as f:
    f.write(str(os.getpid()) + "\n")

if halt:
    with open(os.path.join(cache, "spawns.txt"), encoding="utf-8") as f:
        launches = sum(1 for ln in f if ln.strip()) - 1   # 本次是第几次拉起（0 起）
    mode = halt.get("mode")
    T = int(halt.get("wait_seconds", 30))
    hit = (mode == "exit87"
           or (mode == "exit86_once" and launches == 0)
           or (mode == "exit86_twice" and launches < 2))
    if hit:
        reason = "memory_limit" if mode == "exit87" else "rate_limit_429"
        wait_s = 0 if mode == "exit87" else T
        final = os.path.join(cache, "halt_reason.json")
        tmp = final + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"reason": reason, "wait_seconds": wait_s, "ts": int(time.time())}, f)
        os.replace(tmp, final)   # 原子写（§3.3）
        sys.stdout.flush()
        os._exit(87 if mode == "exit87" else 86)

port_file = os.path.join(cache, "test_port.txt")
with open(port_file, encoding="utf-8") as f:
    port = int(f.read().strip())

pid_file = os.path.join(cache, "server.pid")
with open(pid_file, "w", encoding="utf-8") as f:
    f.write(str(os.getpid()))

with open(os.path.join(cache, "spawns.txt"), "a", encoding="utf-8") as f:
    f.write(str(os.getpid()) + "\n")

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

class Srv(http.server.ThreadingHTTPServer):
    allow_reuse_address = 0
    daemon_threads = True

srv = Srv(("127.0.0.1", port), H)
with open(os.path.join(cache, "ready.log"), "a", encoding="utf-8") as f:
    f.write(str(os.getpid()) + "\n")

def on_stop(signum, frame):
    with open(os.path.join(cache, "graceful.log"), "a", encoding="utf-8") as f:
        f.write(str(os.getpid()) + "\n")
    try:
        srv.shutdown()
    except Exception:
        pass
    os._exit(0)

for sig in (signal.SIGTERM, getattr(signal, "SIGBREAK", signal.SIGTERM)):
    try:
        signal.signal(sig, on_stop)
    except Exception:
        pass

threading.Thread(target=srv.serve_forever, daemon=True).start()
threading.Event().wait(3600)
'''


def _build_node_driver(port: int, tmp_path: Path, scenario: str, cfg_extra: dict | None = None,
                       innocent_pid: int = 0) -> str:
    extra = {"watchdogIntervalMs": 300, "killGraceMs": 300}
    extra.update(cfg_extra or {})
    return textwrap.dedent(
        f"""
        import {{ mock }} from 'node:test';
        import fs from 'node:fs';
        import path from 'node:path';
        import {{ pathToFileURL }} from 'node:url';

        const realSetTimeout = globalThis.setTimeout.bind(globalThis);
        mock.timers.enable({{ apis: ['setInterval', 'setTimeout'] }});

        const cacheDir = {json.dumps(str(tmp_path))};
        const port = {int(port)};
        const logs = [];
        let cleanup = null;
        const ctx = {{
          logger: {{
            info: (m) => logs.push({{ level: 'info', msg: String(m) }}),
            warn: (m) => logs.push({{ level: 'warn', msg: String(m) }}),
            error: (m) => logs.push({{ level: 'error', msg: String(m) }}),
          }},
          // DSH im 通知通道（契约：中文通知走 logger + im）：任何方法调用都记入账本 level='im'
          im: new Proxy({{}}, {{ get: (_t, m) => (...a) => logs.push({{ level: 'im', method: String(m), msg: a.map(String).join(' ') }}) }}),
          effect: (fn) => {{ const r = fn(); cleanup = r; return r; }},
          provide: () => {{}},
        }};

        const {{ apply }} = await import({json.dumps(INDEX_JS.as_uri())});
        const cfg = {{
          port,
          cacheDir,
          ...{json.dumps(extra)},
        }};
        cfg.pythonPath = {json.dumps(sys.executable)};
        // 让被拉起进程运行 dummy 脚本（若 index.js 用 cfg.serverPath 字段；不读该字段则由外层预写包装）
        cfg.serverPath = {json.dumps(str(tmp_path / 'dummy_tgview.py'))};

        async function pump(virtualMs, sliceMs = 40) {{
          const steps = Math.max(1, Math.ceil(virtualMs / 2000));
          for (let i = 0; i < steps; i++) {{
            mock.timers.tick(virtualMs / steps);
            await new Promise(r => realSetTimeout(r, sliceMs));
          }}
        }}
        function readPid() {{
          try {{
            const txt = fs.readFileSync(path.join(cacheDir, 'server.pid'), 'utf8');
            const m = txt.match(/\\d{{2,}}/);
            return m ? parseInt(m[0], 10) : null;
          }} catch {{ return null; }}
        }}
        function spawns() {{
          try {{
            return fs.readFileSync(path.join(cacheDir, 'spawns.txt'), 'utf8')
              .split(/\\r?\\n/).map(s => s.trim()).filter(Boolean).map(Number);
          }} catch {{ return []; }}
        }}
        function pidAlive(pid) {{
          if (!pid) return false;
          try {{ process.kill(pid, 0); return true; }} catch {{ return false; }}
        }}
        async function portServing() {{
          try {{
            const ctrl = new AbortController();
            const t = realSetTimeout(() => ctrl.abort(), 300);
            const r = await fetch(`http://127.0.0.1:${{port}}/`, {{ signal: ctrl.signal }});
            clearTimeout(t);
            return r.ok;
          }} catch {{ return false; }}
        }}
        async function waitServing(want, budgetTicks = 120000) {{
          for (let i = 0; i < 12; i++) {{
            if ((await portServing()) === want) return true;
            await pump(Math.floor(budgetTicks / 12), 80);
          }}
          return (await portServing()) === want;
        }}

        apply(ctx, cfg);

        const result = {{ scenario: {json.dumps(scenario)} }};
        try {{
          if ({json.dumps(scenario)} === 'kill4') {{
            const initialOk = await waitServing(true);
            const pid0 = readPid();
            const roundInfo = [];
            for (let round = 1; round <= 4; round++) {{
              const curPid = readPid() || pid0;
              try {{ process.kill(curPid, 'SIGKILL'); }} catch (e) {{}}
              // 推进 > 60s 探测 + 10s 优雅停超时 + 拉起预算（看门狗最多 60s 后才发现）
              await pump(160000, 60);
              roundInfo.push({{
                round, killedPid: curPid, spawnsCount: spawns().length,
                serving: await portServing(),
              }});
            }}
            // 再推进窗口确认不会随后偷偷再拉起
            await pump(600000, 30);
            result.pid0 = pid0;
            result.rounds = roundInfo;
            result.spawnsTotal = spawns().length;
            result.finalServing = await portServing();
          }} else if ({json.dumps(scenario)} === 'pid_reuse_and_health') {{
            // 场景 1：服务已起后硬杀它，立即将 server.pid 改写为无辜进程 PID（模拟 PID 复用）
            await waitServing(true);
            const oldPid = readPid();
            if (oldPid) try {{ process.kill(oldPid, 'SIGKILL'); }} catch {{}}
            fs.writeFileSync(path.join(cacheDir, 'server.pid'), String({int(innocent_pid)}));
            await pump(200000, 60);
            result.innocentAliveAfter = pidAlive({int(innocent_pid)});
            // 场景 2：新服务拉起后保持健康，观察期间看门狗不重复拉起
            await waitServing(true);
            result.spawnsBeforeHealth = spawns().length;
            result.servingBeforeHealth = await portServing();
            await pump(240000, 40);
            result.spawnsAfterHealth = spawns().length;
          }} else if (['exit86_once', 'exit86_twice', 'exit87', 'stale_halt_reason'].includes({json.dumps(scenario)})) {{
            // 标记退出剧本：虚拟时钟按 VIRT_SLICE_MS 片推进，记录 spawns 数随虚拟时间的变化（延时断言用）
            const scenarioName = {json.dumps(scenario)};
            const sliceMs = {int(VIRT_SLICE_MS)};
            const totalMs = {int(VIRT_TOTAL_MS)};
            let virt = 0;
            const timeline = [{{ virtS: 0, spawns: 0 }}];
            let firstServeVirtS = null;
            while (virt < totalMs) {{
              await pump(sliceMs, 40);
              virt += sliceMs;
              const sp = spawns().length;
              if (timeline[timeline.length - 1].spawns !== sp) {{
                timeline.push({{ virtS: virt / 1000, spawns: sp }});
                if (firstServeVirtS === null && sp > 0 && (await portServing())) firstServeVirtS = virt / 1000;
              }}
            }}
            result.timeline = timeline;
            result.spawnsTotal = spawns().length;
            result.finalServing = await portServing();
            result.firstServeVirtS = firstServeVirtS;
            try {{ result.haltReasonAfter = JSON.parse(fs.readFileSync(path.join(cacheDir, 'halt_reason.json'), 'utf8')); }}
            catch {{ result.haltReasonAfter = null; }}
            try {{ result.watchdogState = JSON.parse(fs.readFileSync(path.join(cacheDir, 'watchdog-state.json'), 'utf8')); }}
            catch {{ result.watchdogState = null; }}
            if (scenarioName) {{ result.scenario = scenarioName; }}
          }}
          result.logs = logs;
          if (cleanup) try {{ cleanup(); }} catch {{}}
          mock.timers.reset();
        }} catch (e) {{
          result.error = String(e && e.stack || e);
          result.logs = logs;
          if (cleanup) try {{ cleanup(); }} catch {{}}
        }}
        process.stdout.write('\\nRESULT_JSON:' + JSON.stringify(result) + '\\n');
        process.exit(0);
        """
    )


def _cleanup_dummy_processes(tmp_path: Path) -> None:
    """只清理 cmdline 中明确包含本临时目录 dummy_tgview.py 的残留进程，绝不碰其他进程。"""
    marker = str(tmp_path / "dummy_tgview.py")
    import psutil
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmd = p.info.get("cmdline") or []
            if any(marker in str(x) for x in cmd):
                p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def _run_node_scenario(tmp_path: Path, scenario: str, extra_cfg: dict | None = None,
                       innocent_pid: int = 0, halt_mode: str | None = None,
                       stale_halt: bool = False) -> dict:
    port = _free_port()
    (tmp_path / "dummy_tgview.py").write_text(DUMMY_PY, encoding="utf-8")
    (tmp_path / "test_port.txt").write_text(str(port), encoding="utf-8")
    if halt_mode:
        (tmp_path / "dummy_halt.json").write_text(
            json.dumps({"mode": halt_mode, "wait_seconds": HALT_WAIT_T}), encoding="utf-8")
    if stale_halt:
        # 陈旧标记：ts 为一天前（非本次进程退出窗口），不得触发 86 延时拉 / 87 保持停等动作
        (tmp_path / "halt_reason.json").write_text(
            json.dumps({"reason": "rate_limit_429", "wait_seconds": HALT_WAIT_T,
                        "ts": int(time.time()) - 86400}), encoding="utf-8")
    drv = tmp_path / f"wd_driver_{scenario}.mjs"
    drv.write_text(_build_node_driver(port, tmp_path, scenario, extra_cfg, innocent_pid),
                   encoding="utf-8")

    proc = subprocess.Popen(
        ["node", str(drv)], cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )
    try:
        out, err = proc.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=10)
        _cleanup_dummy_processes(tmp_path)
        raise AssertionError(f"看门狗 Node 驱动超时（90s）：\nSTDOUT:\n{out[-2000:]}\nSTDERR:\n{err[-2000:]}")

    _cleanup_dummy_processes(tmp_path)
    for line in out.splitlines():
        if line.startswith("RESULT_JSON:"):
            data = json.loads(line[len("RESULT_JSON:"):])
            data["_stderr_tail"] = err[-1000:]
            return data
    raise AssertionError(f"Node 驱动未输出 RESULT_JSON（exit={proc.returncode}）：\nOUT={out}\nERR={err}")


def test_e2e_watchdog_kill_four_times_respawns_three_then_stops_and_alerts(tmp_path):
    # 覆盖：不变量7（进程死 → 看门狗杀干净再拉起，≤3/30min → 停+告警）/ 验收标准4 后半（kill ×4）/ F-4
    """
    Given: index.js 看门狗管理临时 dummy 服务（写入 server.pid，监听临时端口）
    When:  在 30 分钟窗口内连续硬杀进程 4 次（kill ×4），每次给足看门狗探测+杀干净+拉起时间
    Then:  前 3 次死亡后看门狗重新拉起服务（共拉起 3 次）；第 4 次死亡后停手不再拉起；
           且产生显式告警信号（logger.warn/error 或告警关键字日志/告警文件）。
    """
    data = _run_node_scenario(tmp_path, "kill4")
    rounds = data.get("rounds") or []
    assert len(rounds) == 4, f"看门狗场景未完整跑完 4 轮：{data}"

    # 前 3 次拉起生效（每轮后服务重新对外服务），第 4 次后停手
    for r in rounds[:3]:
        assert r["serving"] is True, f"第 {r['round']} 次进程死后看门狗未拉起服务：{r}"
    killed_pids = [r["killedPid"] for r in rounds]
    assert len(set(killed_pids)) == 4, f"每次杀的不是上一轮新拉起的进程（PID 未刷新）：{killed_pids}"

    # 拉起账本：初始 1 次 + 前 3 次重生 = 4 次启动；第 4 次死不产生第 5 次启动
    spawns_log = tmp_path / "spawns.txt"
    spawn_lines = [x for x in spawns_log.read_text(encoding="utf-8").splitlines() if x.strip()] if spawns_log.exists() else []
    assert len(spawn_lines) <= 4, f"30min 内拉起超过 3 次（未封顶停手）：共拉起 {len(spawn_lines)} 次（含初始）"
    assert data.get("finalServing") is False, "第 4 次死后服务又被拉起，未执行停手"

    # 告警信号（ctx.logger.warn/error 或日志中明确告警/上限/停手语义）
    logs = data.get("logs") or []
    alert_logs = [
        l for l in logs
        if l.get("level") in ("warn", "error")
        or any(k in l.get("msg", "").lower() for k in ("告警", "上限", "停手", "alert", "cap", "limit", "circuit"))
    ]
    # 也兼容落盘告警标记（如 cacheDir 下 alert/alarm 文件或 server-auto.log 关键字）
    alert_files = [p for p in tmp_path.iterdir() if any(k in p.name.lower() for k in ("alert", "alarm", "warn"))]
    assert alert_logs or alert_files, (
        f"30min 内第 4 次死后看门狗未产生任何可观测告警信号。全部日志尾部：{logs[-8:]}")


def test_e2e_watchdog_pid_reuse_no_wrong_kill_and_healthy_no_action(tmp_path):
    # 覆盖：不变量7 边界（PID 验身防 PID 复用误杀）/ 验收标准4（杀干净序列 PID 验身）/ K8 §2 进程健康不动作
    """
    Given: 一个与 tgview 无关的存活进程（无辜 sleeper），其 PID 被写入陈旧 server.pid（模拟 PID 复用）；
           随后临时服务正常起来且持续健康
    When:  看门狗跑若干探测周期
    Then:  1) 验身失败的陈旧 PID 不被当作 tgview 服务进程盲目强杀 → 无辜进程仍然存活；
           2) 服务健康时看门狗不做多余杀进程/重拉动作（spawns 账本不再增长）。
    """
    innocent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        data = _run_node_scenario(tmp_path, "pid_reuse_and_health", innocent_pid=innocent.pid)
        assert data.get("innocentAliveAfter") is True and innocent.poll() is None, (
            f"PID 验身失效：陈旧 server.pid 指向无关进程 {innocent.pid}，看门狗却把它误杀了（{data}）")
        assert data.get("servingBeforeHealth") is True or data.get("spawnsBeforeHealth", 0) >= 1, (
            f"看门狗未拉起任何服务：{data}")
        assert data.get("spawnsAfterHealth") == data.get("spawnsBeforeHealth"), (
            "进程健康期间看门狗仍反复拉起新进程（F-4 看门狗只保留进程死再拉起）")
    finally:
        if innocent.poll() is None:
            innocent.kill()
            innocent.wait(timeout=5)


# ---- 标记退出分支（D5/D7）：exit 86 延时拉一次 + 30min 内 2 次封顶；exit 87 保持停；陈旧标记不误判 ----

def _virt_second_spawn_s(data: dict) -> float | None:
    """从 timeline 取「第 2 次拉起」出现的虚拟秒（spawns 从 1 变 2 的时刻）。"""
    for e in data.get("timeline") or []:
        if e.get("spawns", 0) >= 2:
            return float(e["virtS"])
    return None


def _alert_logs(data: dict) -> list[dict]:
    logs = data.get("logs") or []
    return [l for l in logs if l.get("level") in ("warn", "error", "im")
            or any(k in l.get("msg", "").lower() for k in ("告警", "停手", "限流", "内存", "alert", "halt"))]


def test_e2e_watchdog_exit86_waits_T_plus_margin_then_relaunches_once(tmp_path):
    # 覆盖：不变量4/7（exit 86 → 等 T+余量自动拉一次）/ 验收标准4 标记退出分支 / F-4
    """
    Given: dummy 首次拉起即原子写 halt_reason.json {reason:"rate_limit_429", wait_seconds:T=30} 并 exit 86；之后正常运行
    When:  看门狗以虚拟时钟观察 12 分钟（<30min 窗口）
    Then:  看门狗不立即拉起，也不当作崩溃计入 3 次封顶：在约 T+5s（WATCHDOG_429_RETRY_MARGIN_S=5）后拉起恰好 1 次
           （容差 = 1 个虚拟时钟片），之后服务健康不再重复拉起。
    """
    data = _run_node_scenario(tmp_path, "exit86_once", halt_mode="exit86_once")
    assert data.get("spawnsTotal") == 2, f"429 标记停后应自动拉起恰好 1 次（含初始共 2 次启动）：{data}"
    assert data.get("finalServing") is True, f"延时拉起后服务未恢复：{data}"
    t2 = _virt_second_spawn_s(data)
    assert t2 is not None, f"未观察到第 2 次拉起：{data.get('timeline')}"
    expect = HALT_WAIT_T + WATCHDOG_429_RETRY_MARGIN_S
    assert t2 >= expect - VIRT_SLICE_MS / 1000, (
        f"429 标记停后看门狗未等 T+余量就拉起（{t2}s < {expect}s）：{data.get('timeline')}")
    assert t2 <= expect + 120, f"429 标记停后看门狗拖太久才拉起（{t2}s）：{data.get('timeline')}"
    # 标记文件内容核对（dummy 写入的即 §3.3 冻结 schema；看门狗消费后可清理/归档，此处不强制存在）
    hr = data.get("haltReasonAfter")
    assert hr is None or (hr.get("reason") == "rate_limit_429" and hr.get("wait_seconds") == HALT_WAIT_T), hr


def test_e2e_watchdog_exit86_twice_within_30min_stops_and_alerts(tmp_path):
    # 覆盖：不变量4/7（30min 内第 2 次 429 标记停 → 不再自动拉、停手 + 告警，watchdog halted）/ 验收标准4
    """
    Given: dummy 前 2 次拉起均 exit 86（每次写 rate_limit_429 标记，T=30）
    When:  看门狗虚拟时钟观察 12 分钟
    Then:  第 1 次标记停后按 T+余量拉起 1 次；第 2 次标记停后**不再拉起**（总启动数 = 2，服务保持停），
           并产生显式告警（logger warn/error 或 im 通道）；watchdog 状态报 halted（若落盘 watchdog-state.json）。
    """
    data = _run_node_scenario(tmp_path, "exit86_twice", halt_mode="exit86_twice")
    assert data.get("spawnsTotal") == 2, (
        f"30min 内第 2 次 429 标记停后仍自动拉起（共 {data.get('spawnsTotal')} 次启动，应为 2）：{data}")
    assert data.get("finalServing") is False, "第 2 次 429 标记停后服务被拉起（未停手）"
    assert _virt_second_spawn_s(data) is not None, "第 1 次 429 标记停后未按 T+余量拉起"
    assert _alert_logs(data), f"第 2 次 429 标记停后无任何告警信号：{(data.get('logs') or [])[-8:]}"
    ws = data.get("watchdogState")
    if isinstance(ws, dict):
        assert ws.get("state") == "halted", f"到顶停手后 watchdog 状态应为 halted：{ws}"


def test_e2e_watchdog_exit87_memory_keeps_stopped_alerts_with_restart_entry(tmp_path):
    # 覆盖：不变量7/8（exit 87 → 保持停、绝不自动拉起 + 可见内存告警含启动方式）/ 验收标准4、5 / D6
    """
    Given: dummy 每次拉起都写 halt_reason.json {reason:"memory_limit", wait_seconds:0} 并 exit 87
    When:  看门狗虚拟时钟观察 12 分钟
    Then:  看门狗绝不自动拉起（总启动数 = 1，服务保持停）；发出可见告警：提到内存/87 且带重新启动方式
           （重新启动/重启/启动 服务/插件/按钮 等字样，或 im 通知通道）。
    """
    data = _run_node_scenario(tmp_path, "exit87", halt_mode="exit87")
    assert data.get("spawnsTotal") == 1, (
        f"exit 87 内存标记停后看门狗自动拉起了 {data.get('spawnsTotal') - 1} 次（D6：绝不自动重启）：{data}")
    assert data.get("finalServing") is False, "exit 87 后服务被拉起"
    alerts = _alert_logs(data)
    assert alerts, f"exit 87 内存标记停后无任何告警：{(data.get('logs') or [])[-8:]}"
    texts = [str(l.get("msg", "")) for l in alerts]
    assert any(("内存" in t) or ("memory" in t.lower()) or ("87" in t) for t in texts), (
        f"告警未说明内存超阈值/87：{texts}")
    assert any(("启动" in t) or ("重启" in t) or ("restart" in t.lower()) or ("按钮" in t) or ("插件" in t)
               or l.get("level") == "im" for t, l in zip(texts, alerts)), (
        f"内存告警未给出重新启动方式（重新启用插件 / 通知卡「重新启动服务」按钮）：{texts}")
    hr = data.get("haltReasonAfter")
    assert hr is None or hr.get("reason") == "memory_limit", hr


def test_e2e_watchdog_stale_halt_reason_marker_does_not_misfire(tmp_path):
    # 覆盖：不变量7 边界（§3.3：看门狗读 halt_reason.json 须核对新鲜性，陈旧标记不得误触发延时拉/保持停）/ D7
    """
    Given: 缓存目录预置一份陈旧 halt_reason.json（ts = 一天前，reason=rate_limit_429），服务本身正常启动
    When:  看门狗虚拟时钟观察 12 分钟
    Then:  服务正常拉起并保持健康（总启动数 = 1、端口在服务），不被陈旧 86 标记误判为「等待 T」或被 87 语义误停；
           健康期间看门狗不重复拉起。
    """
    data = _run_node_scenario(tmp_path, "stale_halt_reason", stale_halt=True)
    assert data.get("spawnsTotal") == 1, f"健康服务被重复拉起或陈旧标记触发了额外动作：{data}"
    assert data.get("finalServing") is True, f"陈旧标记导致服务未正常运行：{data}"
    assert (data.get("firstServeVirtS") or 0) <= HALT_WAIT_T + WATCHDOG_429_RETRY_MARGIN_S, (
        f"健康服务首拉起不应被陈旧 86 标记拖延到 T+余量之后：{data.get('firstServeVirtS')}s")
