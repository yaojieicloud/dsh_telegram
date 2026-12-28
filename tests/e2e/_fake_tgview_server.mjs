// _fake_tgview_server.mjs — 看门狗 E2E 用的假 tgview 服务（node 代替 python）
// 用法：node _fake_tgview_server.mjs   （环境变量 TGVIEW_CACHE = 缓存目录）
// 行为：监听端口、写 server.pid（纯整数）、记录 spawns.log；轮询 control.json：
//   {"cmd":"exit","code":86,"halt":{"reason":"rate_limit_429","wait_seconds":1}} → 写 halt_reason.json 后以 code 退出
import { createServer } from "node:net";
import { appendFileSync, readFileSync, writeFileSync, existsSync, unlinkSync } from "node:fs";
import { join } from "node:path";

const cache = process.env.TGVIEW_CACHE;
const port = Number(process.env.FAKE_PORT || 0);
if (!cache || !port) { console.error("need TGVIEW_CACHE and FAKE_PORT"); process.exit(2); }
appendFileSync(join(cache, "spawns.log"), `${Date.now()}\n`);
const server = createServer((s) => s.end());
server.listen(port, "127.0.0.1", () => {
  writeFileSync(join(cache, "server.pid"), String(process.pid));
});
const control = join(cache, "control.json");
const tick = setInterval(() => {
  if (!existsSync(control)) return;
  let c;
  try { c = JSON.parse(readFileSync(control, "utf8")); } catch { return; }
  if (c.cmd !== "exit") return;
  try { unlinkSync(control); } catch {}   // 命令已被消费：驾驭器据此同步
  if (c.halt) writeFileSync(join(cache, "halt_reason.json"), JSON.stringify({ ...c.halt, ts: Date.now() / 1000 }));
  clearInterval(tick);
  server.close(() => process.exit(c.code ?? 1));
  setTimeout(() => process.exit(c.code ?? 1), 200);
}, 50);
