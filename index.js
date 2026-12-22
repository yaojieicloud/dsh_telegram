/**
 * DSH Telegram 视图 — Host 半区
 *
 * 职责（P1 仅一件）：保证 tgview_api 在跑。
 * - apply 时探测 127.0.0.1:port；不通则 detach 拉起 server.py
 * - client.js 直连桥接（server 带 CORS *），不经 host 桥接转发
 *
 * 零外部依赖：仅 node: 内置模块。配置来自 cordis.patch.yml 行 config。
 */
import { spawn } from "node:child_process";
import { createConnection } from "node:net";
import { openSync, closeSync, mkdirSync } from "node:fs";
import { join } from "node:path";

const DEFAULT_CONFIG = {
  port: 35999,
  pythonPath: "C:\\Users\\Yaojie\\anaconda3\\python.exe",
  serverPath: "C:\\Users\\Yaojie\\Documents\\GitHub\\dsh_telegram\\tgview_api\\server.py",
  defaultDownloadDir: "C:\\Users\\Yaojie\\Downloads",
  cacheDir: "D:\\dsh-tgview-cache",
};

/** 探测端口是否有人在听 */
function portOpen(port, host = "127.0.0.1", timeout = 800) {
  return new Promise((resolve) => {
    const sock = createConnection({ host, port });
    const done = (ok) => {
      sock.destroy();
      resolve(ok);
    };
    sock.setTimeout(timeout);
    sock.once("connect", () => done(true));
    sock.once("timeout", () => done(false));
    sock.once("error", () => done(false));
  });
}

function ensureServer(config) {
  return portOpen(config.port).then((open) => {
    if (open) return "already running";
    // 日志落盘到缓存目录，别再 ignore——服务出问题时得有线索可查
    let out = "ignore";
    try {
      mkdirSync(config.cacheDir, { recursive: true });
      out = openSync(join(config.cacheDir, "server-auto.log"), "a");
    } catch {
      /* 打不开日志就维持 ignore，别挡启动 */
    }
    const child = spawn(
      config.pythonPath,
      [config.serverPath],
      {
        detached: true,
        stdio: ["ignore", out, out],
        windowsHide: true,
        env: { ...process.env, TGVIEW_CACHE: config.cacheDir },
      }
    );
    child.unref();
    if (out !== "ignore") {
      try {
        closeSync(out);
      } catch {
        /* 子进程已持有副本 */
      }
    }
    return "spawned";
  });
}

export const name = "dsh-tgview";

export function apply(ctx, config = {}) {
  const cfg = { ...DEFAULT_CONFIG, ...config };
  ctx.effect(() => {
    let alive = true;
    ensureServer(cfg).then((r) => {
      if (!alive) return;
      ctx.logger?.info?.(`tgview bridge ${r} on 127.0.0.1:${cfg.port}`);
    });
    // 看门：服务崩了/被杀了 60s 内自动拉起，不用等插件重载
    const t = setInterval(() => {
      ensureServer(cfg)
        .then((r) => {
          if (alive && r === "spawned")
            ctx.logger?.info?.(`tgview bridge respawned on 127.0.0.1:${cfg.port}`);
        })
        .catch(() => {});
    }, 60000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  });
  // 暴露给 client 侧查询（可选）
  ctx.provide?.("tgview", { config: cfg });
}
