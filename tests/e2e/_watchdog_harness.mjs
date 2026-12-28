// _watchdog_harness.mjs — 看门狗 E2E 驾驭器：node _watchdog_harness.mjs <scenario> <cacheDir> <port>
// 导入 index.js，用假 ctx（logger 捕获）+ 假服务跑场景，最后打印一行 JSON 结果。
import { readFileSync, writeFileSync, existsSync, unlinkSync } from "node:fs";
import { join } from "node:path";
import * as netmod from "node:net";
import { createRequire } from "node:module";

const [scenario, cacheDir, portStr] = process.argv.slice(2);
const port = Number(portStr);
process.env.FAKE_PORT = String(port);
process.env.TGVIEW_CACHE = cacheDir;
const here = new URL(".", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const fakeServer = join(here, "_fake_tgview_server.mjs");
const { apply } = await import(new URL("../../index.js", import.meta.url).href);

const logs = [];
const ctx = {
  logger: { info: (m) => logs.push("info:" + m), warn: (m) => logs.push("warn:" + m), error: (m) => logs.push("error:" + m) },
  effect: (fn) => { ctx._dispose = fn(); },
  provide: () => {},
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const spawns = () => (existsSync(join(cacheDir, "spawns.log")) ? readFileSync(join(cacheDir, "spawns.log"), "utf8").trim().split("\n").length : 0);
const state = () => { try { return JSON.parse(readFileSync(join(cacheDir, "watchdog-state.json"), "utf8")).state; } catch { return null; } };
const control = (obj) => writeFileSync(join(cacheDir, "control.json"), JSON.stringify(obj));
const clearControl = () => { try { unlinkSync(join(cacheDir, "control.json")); } catch {} };
const waitSpawns = async (n, ms) => { const t = Date.now(); while (Date.now() < t + ms) { if (spawns() >= n) return true; await sleep(50); } return false; };
const waitPort = async (open, ms) => { const t = Date.now(); while (Date.now() < t + ms) { const o = await new Promise((res) => { const s = netmod.createConnection({ host: "127.0.0.1", port }); s.setTimeout(200); s.once("connect", () => { s.destroy(); res(true); }); s.once("timeout", () => { s.destroy(); res(false); }); s.once("error", () => res(false)); }); if (o === open) return true; await sleep(50); } return false; };


const wd = apply(ctx, { port, pythonPath: process.execPath, serverPath: fakeServer, cacheDir, watchdogIntervalMs: 150, killGraceMs: 600, startupGraceMs: 700 });
await waitSpawns(1, 5000);
const out = { scenario, spawns: 1, notes: {} };
const crash = async (code = 1, halt = null) => {
  control({ cmd: "exit", code, halt });
  { const t = Date.now(); while (Date.now() < t + 5000 && existsSync(join(cacheDir, "control.json"))) await sleep(50); }  // 等假服务消费命令
  await waitPort(false, 5000);
  clearControl();
};

if (scenario === "healthy") {
  await sleep(1200);
  out.spawns = spawns(); out.state = state();
} else if (scenario === "crash4") {
  for (let i = 1; i <= 4; i++) {
    await crash(1);
    if (i < 4) { out.notes[`respawn${i}`] = await waitSpawns(i + 1, 6000); await waitPort(true, 3000); }
  }
  await sleep(1200);
  out.spawns = spawns(); out.halted = wd.st.halted; out.state = state(); out.notes.restartCount = wd.st.restarts;
  out.notes.lastMsg = wd.st.notifications.at(-1)?.msg || "";
} else if (scenario === "pidreuse") {
  control({ cmd: "exit", code: 1 });
  await waitPort(false, 3000);
  writeFileSync(join(cacheDir, "server.pid"), String(process.pid));   // 伪造 PID 复用：指向本驾驭器进程
  out.notes.respawned = await waitSpawns(2, 6000);
  await sleep(500);
  out.spawns = spawns(); out.notes.harnessAlive = true; out.notes.skipped = wd.st.log.some((l) => l.includes("不杀"));
} else if (scenario === "rate429") {
  await crash(86, { reason: "rate_limit_429", wait_seconds: 1 });
  await sleep(700);
  out.notes.beforeT = spawns();                        // T+余量=6s 前：不应拉起
  out.notes.respawned = await waitSpawns(2, 20000);     // 6s 后拉起一次
  out.notes.msg = wd.st.notifications[0]?.msg || "";
  await waitPort(true, 3000);
  await crash(86, { reason: "rate_limit_429", wait_seconds: 1 });   // 30min 内第 2 次
  { const t = Date.now(); while (Date.now() < t + 10000 && !wd.st.halted) await sleep(100); }
  out.spawns = spawns(); out.halted = wd.st.halted; out.state = state();
  out.notes.msg2 = wd.st.notifications.at(-1)?.msg || "";
} else if (scenario === "memory") {
  await crash(87, { reason: "memory_limit", wait_seconds: 0 });
  { const t = Date.now(); while (Date.now() < t + 10000 && !wd.st.halted) await sleep(100); await sleep(1500); }
  out.spawns = spawns(); out.halted = wd.st.halted; out.state = state();
  out.notes.msg = wd.st.notifications.at(-1)?.msg || "";
  out.notes.restarted = await wd.manualRestart();
  out.notes.respawned = await waitSpawns(2, 6000);
}
out.notifications = wd.st.notifications.map((n) => ({ channels: n.channels, msg: n.msg }));
out.ticks = wd.st.ticks; out.lastExit = wd.st.lastExit; out.crashes = wd.st.crashes.length; out.stops429 = wd.st.stops429.length; out.log = wd.st.log.slice(-12);
ctx._dispose?.();
console.log("RESULT " + JSON.stringify(out));
process.exit(0);
