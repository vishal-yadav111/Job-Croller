// Single-command launcher for JobPilot OS:  npm run dev
// - Installs/updates backend (.venv) and frontend (node_modules) automatically when needed.
// - Checks Postgres & Redis; if Redis is unavailable, skips Celery workers/beat and runs pipelines in-process.
// - Runs API, Dashboard (and Celery workers/beat when Redis is up) inside THIS single terminal with prefixed logs.
// - Ctrl+C cleanly stops every child process. No extra PowerShell windows are opened.

import { spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const IS_WIN = process.platform === "win32";
const BACKEND = path.join(ROOT, "backend");
const FRONTEND = path.join(ROOT, "frontend");
const VENV = path.join(BACKEND, ".venv");
const PY = path.join(VENV, IS_WIN ? "Scripts\\python.exe" : "bin/python");
const NPM = IS_WIN ? "npm.cmd" : "npm";
const RUN_DIR = path.join(ROOT, ".run");
const ENV_FILE = path.join(ROOT, ".env");
const ENV_EXAMPLE = path.join(ROOT, ".env.example");

const COLOR = {
  reset: "\x1b[0m",
  bold: "\x1b[1m",
  dim: "\x1b[2m",
  cyan: "\x1b[36m",
  green: "\x1b[32m",
  yellow: "\x1b[33m",
  red: "\x1b[31m",
  magenta: "\x1b[35m",
  blue: "\x1b[34m",
};

const log = (tag, color, msg) => {
  process.stdout.write(`${color}[${tag}]${COLOR.reset} ${msg}\n`);
};

const sha256 = (file) => crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");

function runSync(cmd, args, opts = {}) {
  const res = spawnSync(cmd, args, {
    stdio: "inherit",
    cwd: ROOT,
    shell: IS_WIN && cmd.endsWith(".cmd"),
    ...opts,
  });
  if (res.status !== 0) {
    process.exit(res.status ?? 1);
  }
}

function readEnvValue(key) {
  if (!fs.existsSync(ENV_FILE)) return "";
  const lines = fs.readFileSync(ENV_FILE, "utf8").split(/\r?\n/);
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq < 0) continue;
    if (trimmed.slice(0, eq).trim() === key) {
      return trimmed.slice(eq + 1).trim().replace(/^['"]|['"]$/g, "");
    }
  }
  return "";
}

function ensureEnvFile() {
  if (!fs.existsSync(ENV_FILE)) {
    fs.copyFileSync(ENV_EXAMPLE, ENV_FILE);
    log("setup", COLOR.yellow, "Created .env from .env.example. Fill in DATABASE_URL and GOOGLE_API_KEY, then re-run npm run dev.");
    process.exit(1);
  }
  fs.mkdirSync(RUN_DIR, { recursive: true });
  fs.mkdirSync(path.join(ROOT, "secrets"), { recursive: true });
}

function findSystemPython() {
  const candidates = IS_WIN ? ["py", "python"] : ["python3", "python"];
  for (const cmd of candidates) {
    const res = spawnSync(cmd, ["--version"], { stdio: "pipe" });
    if (res.status === 0) return cmd;
  }
  log("setup", COLOR.red, "Python not found. Install Python 3.11+ and re-run npm run dev.");
  process.exit(1);
}

function ensureBackendDeps() {
  if (!fs.existsSync(PY)) {
    const sysPy = findSystemPython();
    log("setup", COLOR.cyan, "Creating backend Python virtual environment...");
    runSync(sysPy, ["-m", "venv", VENV]);
  }
  const reqFile = path.join(BACKEND, "requirements.txt");
  const stampFile = path.join(VENV, ".requirements.sha256");
  const hash = sha256(reqFile);
  if (!fs.existsSync(stampFile) || fs.readFileSync(stampFile, "utf8").trim() !== hash) {
    log("setup", COLOR.cyan, "Installing backend Python packages...");
    runSync(PY, ["-m", "pip", "install", "--upgrade", "pip", "--quiet", "--disable-pip-version-check"]);
    runSync(PY, ["-m", "pip", "install", "--prefer-binary", "--disable-pip-version-check", "-r", reqFile]);
    fs.writeFileSync(stampFile, hash);
  }
  log("setup", COLOR.green, "Backend packages ready.");
}

function ensureFrontendDeps() {
  const lockFile = path.join(FRONTEND, "package-lock.json");
  const stampFile = path.join(FRONTEND, "node_modules", ".lock.sha256");
  const hash = sha256(lockFile);
  if (!fs.existsSync(path.join(FRONTEND, "node_modules")) || !fs.existsSync(stampFile) || fs.readFileSync(stampFile, "utf8").trim() !== hash) {
    log("setup", COLOR.cyan, "Installing frontend packages...");
    runSync(NPM, ["install", "--no-audit", "--no-fund"], { cwd: FRONTEND });
    fs.mkdirSync(path.dirname(stampFile), { recursive: true });
    fs.writeFileSync(stampFile, hash);
  }
  log("setup", COLOR.green, "Frontend packages ready.");
}

function checkRedis() {
  if (process.env.SKIP_REDIS === "1" || readEnvValue("SKIP_REDIS") === "1") {
    return { ok: false, reason: "SKIP_REDIS=1" };
  }
  const probe = `
import asyncio, sys
sys.path.insert(0, "${BACKEND.replace(/\\/g, "/")}")
from app.core.config import Settings
from redis.asyncio import Redis
async def main():
    s = Settings()
    c = Redis.from_url(s.redis_url, socket_connect_timeout=2.5, socket_timeout=2.5)
    try:
        await c.ping()
    finally:
        await c.aclose()
asyncio.run(main())
`;
  const res = spawnSync(PY, ["-c", probe], { stdio: "pipe", cwd: ROOT });
  if (res.status === 0) return { ok: true };
  const err = (res.stderr || res.stdout || "").toString().trim().split(/\r?\n/).pop() || "unreachable";
  return { ok: false, reason: err.slice(0, 140) };
}

function checkPostgres() {
  const probe = `
import asyncio, sys
sys.path.insert(0, "${BACKEND.replace(/\\/g, "/")}")
from app.core.config import Settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
async def main():
    s = Settings()
    e = create_async_engine(s.database_url, pool_size=1, max_overflow=0, connect_args={"timeout": 8})
    try:
        async with e.connect() as conn:
            await conn.execute(text("SELECT 1"))
    finally:
        await e.dispose()
asyncio.run(main())
`;
  const res = spawnSync(PY, ["-c", probe], { stdio: "pipe", cwd: ROOT });
  if (res.status === 0) return { ok: true };
  const err = (res.stderr || res.stdout || "").toString().trim().split(/\r?\n/).pop() || "unreachable";
  return { ok: false, reason: err.slice(0, 180) };
}

const children = [];
let shuttingDown = false;

function pipeLines(stream, name, color) {
  if (!stream) return;
  const rl = readline.createInterface({ input: stream });
  rl.on("line", (line) => {
    if (line.trim()) log(name, color, line);
  });
}

function startService(name, color, cmd, args, opts = {}) {
  const child = spawn(cmd, args, {
    cwd: opts.cwd || ROOT,
    env: { ...process.env, PYTHONPATH: BACKEND, PYTHONUNBUFFERED: "1", ...(opts.env || {}) },
    stdio: ["ignore", "pipe", "pipe"],
    shell: IS_WIN && cmd.endsWith(".cmd"),
  });
  children.push({ name, child });
  pipeLines(child.stdout, name, color);
  pipeLines(child.stderr, name, color);
  child.on("exit", (code, signal) => {
    if (!shuttingDown) {
      log(name, COLOR.red, `exited (code=${code ?? "null"}, signal=${signal ?? "null"})`);
    }
  });
  return child;
}

function shutdown(signal) {
  if (shuttingDown) return;
  shuttingDown = true;
  log("dev", COLOR.yellow, `Stopping all services (${signal})...`);
  for (const { child } of children) {
    if (!child.pid || child.killed) continue;
    if (IS_WIN) {
      spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
    } else {
      try {
        child.kill("SIGTERM");
      } catch {
        // already gone
      }
    }
  }
  setTimeout(() => process.exit(0), 250);
}

process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));

async function main() {
  console.log(`${COLOR.bold}JobPilot OS${COLOR.reset} ${COLOR.dim}(single-terminal launcher)${COLOR.reset}\n`);
  ensureEnvFile();
  ensureBackendDeps();
  ensureFrontendDeps();

  log("check", COLOR.cyan, "Checking Postgres...");
  const pg = checkPostgres();
  if (!pg.ok) {
    log("check", COLOR.red, `Postgres unreachable: ${pg.reason}`);
    log("check", COLOR.yellow, "Fix DATABASE_URL in .env and re-run npm run dev.");
    process.exit(1);
  }
  log("check", COLOR.green, "Postgres connected.");

  log("check", COLOR.cyan, "Checking Redis...");
  const redis = checkRedis();
  if (redis.ok) {
    log("check", COLOR.green, "Redis connected — starting full stack (API, workers, scheduler, dashboard).");
  } else {
    log("check", COLOR.yellow, `Redis unavailable (${redis.reason}) — skipping Redis/Celery workers.`);
    log("check", COLOR.yellow, "API will run pipelines & actions in-process inside this terminal.");
  }

  console.log("");
  startService("api", COLOR.cyan, PY, ["backend/run_api.py"], {
    env: redis.ok ? {} : { REDIS_DISABLED: "1" },
  });

  if (redis.ok) {
    const celeryArgs = ["-m", "celery", "-A", "app.workers.celery_app:celery_app"];
    startService("worker", COLOR.green, PY, [
      ...celeryArgs, "worker", "--pool=solo", "-Q", "default,hunting,research", "-n", "main@%h", "--loglevel=INFO",
    ]);
    startService("outbound", COLOR.magenta, PY, [
      ...celeryArgs, "worker", "--pool=solo", "-Q", "outbound", "-n", "outbound@%h", "--loglevel=INFO",
    ]);
    startService("beat", COLOR.yellow, PY, [
      ...celeryArgs, "beat", "--loglevel=INFO", `--schedule=${path.join(RUN_DIR, "celerybeat-schedule")}`,
    ]);
  }

  startService("web", COLOR.blue, NPM, ["run", "dev"], { cwd: FRONTEND });

  console.log("");
  log("dev", COLOR.green, "All logs stream here. Press Ctrl+C to stop everything.");
  log("dev", COLOR.dim, "Dashboard: http://localhost:3000   |   API docs: http://localhost:8000/docs");
  console.log("");
}

await main();
