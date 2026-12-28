/**
 * DSH Telegram 视图 — Host 半区（看门狗，REQ-7-1-8 重写）
 *
 * 职责：保证 tgview_api 在跑，且只按「标记退出 vs 无标记崩溃」处理：
 *  - 无标记崩溃（非 86/87 且无新鲜 halt_reason.json）→ 杀干净再拉起（server.pid 纯整数 PID + 进程表/命令行验身
 *    → 优雅停 → killGraceMs 超时强杀 → 验死 + 端口放开 → 拉起），30min 内 ≤3 次；第 4 次死 → 停手 + 告警（watchdog=halted）
 *  - exit 86（429 标记停）→ 读 halt_reason.json 得 T → 等 T + WATCHDOG_429_RETRY_MARGIN_S → 自动拉起一次；
 *    30min 内第 2 次 429 停 → 不再拉、停手 + 告警
 *  - exit 87（内存标记停）→ 保持停、绝不自动拉起，告警含启动方式（重新启用插件 / 通知卡「重新启动服务」）
 *  - 每次拉起前按大小切 server-auto.log（>LOG_MAX_MB rename→新建，保留 3 份）
 *  - 中文通知走 DSH（ctx.logger + im/notify 通道，能通哪条走哪条）；看门狗不建连接、不盯内存
 *  - watchdog-state.json 落盘 ok|halted，供服务 /queue 的 watchdog 字段读取
 *
 * 零外部依赖：仅 node: 内置模块 + 本机 powershell/taskkill（Windows）。配置来自 cordis.patch.yml 行 config。
 */
import { spawn, execFileSync } from "node:child_process";
import { createConnection } from "node:net";
import { closeSync, existsSync, mkdirSync, openSync, readdirSync, renameSync, statSync, writeFileSync, readFileSync, unlinkSync } from "node:fs";
import { join, dirname } from "node:path";

/** 冻结常量（与 tgview_api/config.py §3.8 对齐；index.js 无法 import Python，照抄一份） */
export const FROZEN = Object.freeze({
  WATCHDOG_MAX_RESTARTS: 3,
  WATCHDOG_WINDOW_MIN: 30,
  WATCHDOG_429_MAX_STOPS: 2,
  WATCHDOG_429_RETRY_MARGIN_S: 5,
  LOG_MAX_MB: 50,
  LOG_BACKUP_COUNT: 3,
  EXIT_RATE_LIMIT_429: 86,
  EXIT_MEMORY_LIMIT: 87,
});

const DEFAULT_CONFIG = {
  port: 35999,
  pythonPath: "C:\\Users\\Yaojie\\anaconda3\\python.exe",
  serverPath: "C:\\Users\\Yaojie\\Documents\\GitHub\\dsh_telegram\\tgview_api\\server.py",
  defaultDownloadDir: "C:\\Users\\Yaojie\\Downloads",
  cacheDir: "D:\\dsh-tgview-cache",
  watchdogIntervalMs: 60_000,   // 巡检间隔（验收 E2E 用虚拟时钟加速时调小）
  killGraceMs: 10_000,          // 优雅停等待，超时强杀
  startupGraceMs: 8_000,        // 拉起后等待监听的宽限（期间不重复拉起）
  logMaxBytes: FROZEN.LOG_MAX_MB * 1024 * 1024,
};

/** ---------- 基础：端口探测 / 进程验身 / 文件 ---------- */

function portOpen(port, host = "127.0.0.1", timeout = 800) {
  return new Promise((resolve) => {
    const sock = createConnection({ host, port });
    const done = (ok) => { sock.destroy(); resolve(ok); };
    sock.setTimeout(timeout);
    sock.once("connect", () => done(true));
    sock.once("timeout", () => done(false));
    sock.once("error", () => done(false));
  });
}

/** server.pid：纯整数 PID 文本； anything else → null */
export function readPid(cacheDir) {
  try {
    const raw = readFileSync(join(cacheDir, "server.pid"), "utf8").trim();
    return /^\d{1,10}$/.test(raw) ? Number(raw) : null;
  } catch { return null; }
}

/** 进程表 + 命令行验身：PID 存活且命令行含服务脚本名才算"我们的服务"（防 PID 复用误杀） */
export function identifyProcess(pid, serverPath) {
  if (!pid || pid <= 0) return { alive: false, ours: false, cmdline: "" };
  let cmdline = "";
  try {
    cmdline = execFileSync("powershell", ["-NoProfile", "-NonInteractive", "-Command",
      `(Get-CimInstance Win32_Process -Filter "ProcessId=${Number(pid)}").CommandLine`],
      { encoding: "utf8", timeout: 8000, windowsHide: true }).trim();
  } catch { /* 查不到（已退出 / 无权限） */ }
  const alive = cmdline.length > 0 || tasklistHas(pid);
  const base = serverPath.split(/[\\/]/).pop();
  return { alive, ours: alive && cmdline.includes(base), cmdline };
}

function tasklistHas(pid) {
  try {
    const out = execFileSync("tasklist", ["/FI", `PID eq ${Number(pid)}`, "/NH", "/FO", "CSV"], { encoding: "utf8", timeout: 8000, windowsHide: true });
    return out.includes(`"${Number(pid)}"`);
  } catch { return false; }
}

export function readHaltReason(cacheDir) {
  try {
    const d = JSON.parse(readFileSync(join(cacheDir, "halt_reason.json"), "utf8"));
    if (d && (d.reason === "rate_limit_429" || d.reason === "memory_limit")) return d;
  } catch { /* 无标记 */ }
  return null;
}

/** 新鲜性：ts 落在本次退出窗口（exit 时刻前后 tolerance 秒）才算本次的标记 */
export function isFreshHalt(halt, exitAt, toleranceS = 120) {
  if (!halt || typeof halt.ts !== "number") return false;
  return Math.abs(halt.ts * 1000 - exitAt) <= toleranceS * 1000;
}

function atomicJson(path, obj) {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(obj));
  renameSync(tmp, path);
}

let _lastWatchdogState = null;

export function writeWatchdogState(cacheDir, state, extra = {}) {
  if (_lastWatchdogState === state && state === "ok") return;   // 健康态不重复落盘
  _lastWatchdogState = state;
  try { atomicJson(join(cacheDir, "watchdog-state.json"), { state, ts: Date.now() / 1000, ...extra }); } catch { /* 尽力 */ }
}

/** ---------- 杀干净序列 ---------- */

export async function killClean(pid, serverPath, { graceMs = 10_000, port = 35999, log = () => {} } = {}) {
  const report = { pid, verified: false, graceful: false, forced: false, dead: false, portFree: false, skipped: false };
  const ident = identifyProcess(pid, serverPath);
  if (!ident.alive) { report.dead = true; report.portFree = !(await portOpen(port)); return report; }
  if (!ident.ours) {
    // PID 被别的进程复用：绝不误杀
    log(`pid ${pid} 存活但命令行不是本服务（${ident.cmdline.slice(0, 60)}…），不杀`);
    report.skipped = true;
    report.dead = false;
    return report;
  }
  report.verified = true;
  const deadline = Date.now() + graceMs;
  try { process.kill(pid, "SIGINT"); } catch { /* 已退出 */ }
  while (Date.now() < deadline) {
    if (!(await aliveQuick(pid))) { report.graceful = true; break; }
    await sleep(200);
  }
  if (!report.graceful) {
    try { execFileSync("taskkill", ["/PID", String(pid), "/F", "/T"], { encoding: "utf8", timeout: 15_000, windowsHide: true }); report.forced = true; } catch { /* 已退出 */ }
  }
  const verifyDeadline = Date.now() + 5000;
  while (Date.now() < verifyDeadline) {
    if (!(await aliveQuick(pid)) && !(await portOpen(port, "127.0.0.1", 300))) { report.dead = true; report.portFree = true; break; }
    await sleep(200);
  }
  return report;
}

async function aliveQuick(pid) {
  return new Promise((resolve) => {
    try { process.kill(pid, 0); resolve(true); } catch { resolve(false); }
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** ---------- 日志切分（拉起边界：旧子进程已死、句柄已关） ---------- */

export function splitServerLog(cacheDir, maxBytes = DEFAULT_CONFIG.logMaxBytes, keep = FROZEN.LOG_BACKUP_COUNT) {
  const logPath = join(cacheDir, "server-auto.log");
  try {
    const st = statSync(logPath);
    if (st.size <= maxBytes) return false;
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    renameSync(logPath, `${logPath}.${stamp}`);
    const backups = readdirSync(cacheDir).filter((n) => n.startsWith("server-auto.log.")).sort();
    while (backups.length > keep) { try { unlinkSync(join(cacheDir, backups.shift())); } catch { /* ignore */ } }
    return true;
  } catch { return false; }
}

/** ---------- 通知（中文，DSH logger + im/notify 通道） ---------- */

export function notify(ctx, msg, { level = "warn", actions = null } = {}) {
  const channels = [];
  const logger = ctx?.logger;
  try {
    if (logger && typeof logger[level] === "function") { logger[level](msg); channels.push("logger"); }
    else if (logger && typeof logger.info === "function") { logger.info(msg); channels.push("logger"); }
  } catch { /* ignore */ }
  // 可见通道：DSH 宿主的 im / notify / toast 哪个可用就走哪个（接口名按宿主实际为准，逐个尝试）
  const candidates = [
    () => ctx?.im?.notify?.({ text: msg, actions }),
    () => ctx?.im?.send?.({ text: msg, actions }),
    () => ctx?.notify?.({ text: msg, level, actions }),
    () => ctx?.toast?.(msg),
    () => ctx?.alert?.({ text: msg, actions }),
  ];
  for (const tryCh of candidates) {
    try { const r = tryCh(); if (r !== undefined) { channels.push("visible"); break; } } catch { /* 下一条 */ }
  }
  return channels;
}

export const TEXT = {
  rate429: (T, margin) => `TG/代理限流：连续 10 次 429，需等约 ${T} 秒。服务已干净停（进度存盘），看门狗 ${T + margin} 秒后自动拉起；反复限流则停手等你。`,
  rate429Halted: () => `TG/代理限流反复到顶：30 分钟内第 2 次 429 标记停，看门狗不再自动拉起、已停手。请等代理限流过去后重新启用插件，或点「重新启动服务」。`,
  memory: (gb) => `tgview 服务内存超过 ${gb} GiB，已干净停（进度存盘、断点可续）。看门狗不会自动重启：请在方便时重新启用插件，或点「重新启动服务」。`,
  crash: (n, max) => `tgview 服务无标记崩溃（30 分钟内第 ${n}/${max + 1} 次）：已杀干净重新拉起。`,
  crashHalted: (max) => `tgview 服务 30 分钟内第 ${max + 1} 次崩溃，看门狗已停手、不再自动拉起。请查看 ${"server-auto.log"} 后重新启用插件。`,
};

/** ---------- 看门狗主体 ---------- */

export function createWatchdog(ctx, cfgIn) {
  const cfg = { ...DEFAULT_CONFIG, ...cfgIn };
  const windowMs = FROZEN.WATCHDOG_WINDOW_MIN * 60_000;
  const st = {
    crashes: [],            // 无标记崩溃时刻
    stops429: [],           // 429 标记停时刻
    halted: false,
    haltReason: "",
    child: null,
    lastExit: null,         // { code, at }
    relaunchTimer: null,
    ticks: 0,
    log: [],
    notifications: [],      // { msg, channels }
    restarts: 0,
  };
  const log = (m) => { st.log.push(`${new Date().toISOString()} ${m}`); try { ctx?.logger?.info?.(m); } catch { /* ignore */ } };
  const say = (msg, opts) => { const ch = notify(ctx, msg, opts); st.notifications.push({ msg, channels: ch }); log(`notify[${ch.join("+") || "none"}] ${msg}`); };

  const inWindow = (arr, now) => arr.filter((t) => now - t < windowMs);

  function spawnServer(reason) {
    splitServerLog(cfg.cacheDir, cfg.logMaxBytes);
    let out = "ignore";
    try { mkdirSync(cfg.cacheDir, { recursive: true }); out = openSync(join(cfg.cacheDir, "server-auto.log"), "a"); } catch { /* 打不开日志就 ignore */ }
    const child = spawn(cfg.pythonPath, [cfg.serverPath], {
      detached: true, stdio: ["ignore", out, out], windowsHide: true,
      env: { ...process.env, TGVIEW_CACHE: cfg.cacheDir },
    });
    child.on("exit", (code, signal) => { st.lastExit = { code: code ?? (signal ? -1 : 0), at: Date.now() }; });
    child.on("error", (e) => log(`spawn error ${e?.message}`));
    child.unref();
    if (out !== "ignore") { try { closeSync(out); } catch { /* 子进程已持有副本 */ } }
    st.child = child;
    st.lastSpawnAt = Date.now();
    st.restarts += reason === "restart" ? 1 : 0;
    log(`spawned (${reason})`);
    return "spawned";
  }

  async function ensureRunning() {
    if (await portOpen(cfg.port)) return "already running";
    return spawnServer("start");
  }

  function halt(reason, msg) {
    if (st.halted) return;
    st.halted = true;
    st.haltReason = reason;
    writeWatchdogState(cfg.cacheDir, "halted", { reason });
    say(msg, { level: "error", actions: [{ label: "重新启动服务", run: () => manualRestart() }] });
  }

  function manualRestart() {
    // 人工启动方式之二：通知卡「重新启动服务」/ 重新启用插件
    st.halted = false;
    st.haltReason = "";
    st.crashes = [];
    st.stops429 = [];
    writeWatchdogState(cfg.cacheDir, "ok");
    return ensureRunning();
  }

  async function tick() {
    st.ticks += 1;
    const now = Date.now();
    if (await portOpen(cfg.port)) {
      if (!st.halted) writeWatchdogState(cfg.cacheDir, "ok");
      return "healthy";
    }
    if (st.lastSpawnAt && now - st.lastSpawnAt < (cfg.startupGraceMs ?? 8000)) {
      return "starting";                 // 刚拉起、尚未监听：不重复拉起
    }
    // 端口没开：分类本次退出
    const exit = st.lastExit && now - st.lastExit.at < 120_000 ? st.lastExit : null;
    const haltMark = readHaltReason(cfg.cacheDir);
    const fresh = isFreshHalt(haltMark, exit ? exit.at : now);
    const code = exit ? exit.code : null;

    if (code === FROZEN.EXIT_RATE_LIMIT_429 || (fresh && haltMark.reason === "rate_limit_429")) {
      st.stops429 = inWindow(st.stops429, now);
      if (!st.stops429.length || now - st.stops429[st.stops429.length - 1] > 5000) st.stops429.push(now);
      const T = Number(haltMark?.wait_seconds) || 0;
      const margin = FROZEN.WATCHDOG_429_RETRY_MARGIN_S;
      if (st.stops429.length >= FROZEN.WATCHDOG_429_MAX_STOPS) {
        halt("429_capped", TEXT.rate429Halted());
        return "halted-429";
      }
      if (st.relaunchTimer) return "waiting-429";
      say(TEXT.rate429(T, margin), { level: "warn" });
      st.relaunchTimer = setTimeout(() => {
        st.relaunchTimer = null;
        killClean(readPid(cfg.cacheDir), cfg.serverPath, { graceMs: cfg.killGraceMs, port: cfg.port, log })
          .then(() => spawnServer("restart"))
          .catch(() => {});
      }, (T + margin) * 1000);
      return "scheduled-429";
    }
    if (code === FROZEN.EXIT_MEMORY_LIMIT || (fresh && haltMark.reason === "memory_limit")) {
      if (!st.halted) halt("memory", TEXT.memory(6));
      return "halted-memory";
    }
    // 无标记崩溃
    st.crashes = inWindow(st.crashes, now);
    st.crashes.push(now);
    if (st.crashes.length > FROZEN.WATCHDOG_MAX_RESTARTS) {
      halt("crash_capped", TEXT.crashHalted(FROZEN.WATCHDOG_MAX_RESTARTS));
      return "halted-crash";
    }
    const pid = readPid(cfg.cacheDir);
    const rep = await killClean(pid, cfg.serverPath, { graceMs: cfg.killGraceMs, port: cfg.port, log });
    log(`kill-clean pid=${pid} verified=${rep.verified} graceful=${rep.graceful} forced=${rep.forced} dead=${rep.dead} portFree=${rep.portFree} skipped=${rep.skipped}`);
    // pid 被别的进程复用：不杀它；端口没开 = 我们的服务确实死了，照常拉起
    spawnServer("restart");
    say(TEXT.crash(st.crashes.length, FROZEN.WATCHDOG_MAX_RESTARTS), { level: "warn" });
    return "restarted";
  }

  return { cfg, st, ensureRunning, tick, manualRestart, halt, say, log };
}

export const name = "dsh-tgview";

export function apply(ctx, config = {}) {
  const cfg = { ...DEFAULT_CONFIG, ...config };
  const wd = createWatchdog(ctx, cfg);
  ctx.effect(() => {
    let alive = true;
    let timer = null;
    let ticking = false;
    wd.ensureRunning().then((r) => {
      if (!alive) return;
      wd.log(`tgview bridge ${r} on 127.0.0.1:${cfg.port}`);
      writeWatchdogState(cfg.cacheDir, "ok");
    });
    timer = setInterval(async () => {
      if (!alive || ticking) return;
      ticking = true;
      try { await wd.tick(); } catch (e) { wd.log(`tick error ${e?.message}`); } finally { ticking = false; }
    }, cfg.watchdogIntervalMs);
    return () => {
      alive = false;
      clearInterval(timer);
      if (wd.st.relaunchTimer) clearTimeout(wd.st.relaunchTimer);
    };
  });
  // 暴露给 client 侧查询（可选）+ 人工「重新启动服务」入口
  ctx.provide?.("tgview", { config: cfg, watchdog: wd, restart: () => wd.manualRestart() });
  return wd;
}
