import { randomUUID } from "node:crypto";
import { constants, type Dir, type Stats } from "node:fs";
import {
  type FileHandle,
  lstat,
  mkdir,
  open,
  opendir,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const MAX_SESSION_ENTRIES = 100_000;

export interface SessionScanBudget {
  entries: number;
}

export function sessionScanBudget(): SessionScanBudget {
  return { entries: MAX_SESSION_ENTRIES };
}

/**
 * Whether codex still holds the persisted rollout for `threadId` — written as
 * `CODEX_HOME/sessions/YYYY/MM/DD/rollout-<timestamp>-<threadId>.jsonl` — i.e.
 * whether `thread/resume` can restore the thread natively. Mirrors codex's own
 * CODEX_HOME resolution (env override, else ~/.codex).
 */
export async function hasCodexThreadState(threadId: string): Promise<boolean> {
  if (!threadId) return false;
  const rollout = await findCodexRollout(
    path.join(codexHome(), "sessions"),
    await resolveCodexSessionThread(undefined, threadId),
  ).catch(() => undefined);
  return rollout !== undefined;
}

export async function findCodexRollout(
  dir: string,
  threadId: string,
  budget: SessionScanBudget = sessionScanBudget(),
): Promise<string | undefined> {
  const suffix = `-${threadId}.jsonl`;
  const pending = [dir];
  for (let next = pending.pop(); next !== undefined; next = pending.pop()) {
    let folder: Dir;
    try {
      folder = await opendir(next);
    } catch {
      continue;
    }
    for await (const entry of folder) {
      budget.entries -= 1;
      if (budget.entries < 0) {
        throw new Error("Too many session files to search");
      }
      const file = path.join(next, entry.name);
      if (entry.isDirectory()) pending.push(file);
      else if (
        entry.isFile() &&
        entry.name.startsWith("rollout-") &&
        entry.name.endsWith(suffix)
      ) {
        return file;
      }
    }
  }
  return undefined;
}

function codexHome(): string {
  return process.env.CODEX_HOME || path.join(os.homedir(), ".codex");
}

const THREAD_ID_PATTERN = /^[A-Za-z0-9-]{1,64}$/;
const MAX_SUCCESSOR_HOPS = 32;

function sessionThreadDir(home: string | undefined): string {
  return path.join(
    home || codexHome(),
    "sessions",
    "posthog-thread-successors",
  );
}

export async function recordCodexSessionThread(
  home: string | undefined,
  sessionId: string,
  threadId: string,
  owns: () => boolean = () => true,
): Promise<boolean> {
  if (!THREAD_ID_PATTERN.test(sessionId) || !THREAD_ID_PATTERN.test(threadId)) {
    throw new Error("Invalid codex thread id");
  }
  if (process.platform !== "linux") return owns();
  const dir = sessionThreadDir(home);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  if (!(await isPrivateDirectory(dir))) {
    throw new Error("Successor folder is not private");
  }
  const record = path.join(dir, sessionId);
  const previous = await readThreadId(record);
  if (!(await publish(dir, sessionId, threadId, owns))) return false;
  if (owns()) return true;
  if (THREAD_ID_PATTERN.test(previous)) {
    await publish(dir, sessionId, previous, () => true);
  } else {
    await rm(record, { force: true });
  }
  return false;
}

async function publish(
  dir: string,
  sessionId: string,
  threadId: string,
  owns: () => boolean,
): Promise<boolean> {
  const staging = path.join(dir, `.${sessionId}.${randomUUID()}`);
  try {
    await writeFile(staging, threadId, { mode: 0o600, flag: "wx" });
    if (!owns()) return false;
    await rename(staging, path.join(dir, sessionId));
    return true;
  } finally {
    await rm(staging, { force: true });
  }
}

export async function resolveCodexSessionThread(
  home: string | undefined,
  sessionId: string,
): Promise<string> {
  const dir = sessionThreadDir(home);
  if (process.platform !== "linux" || !(await isPrivateDirectory(dir))) {
    return sessionId;
  }
  const sessions = path.join(home || codexHome(), "sessions");
  const archived = path.join(home || codexHome(), "archived_sessions");
  const budget = sessionScanBudget();
  const seen = new Set<string>();
  let threadId = sessionId;
  while (
    THREAD_ID_PATTERN.test(threadId) &&
    !seen.has(threadId) &&
    seen.size < MAX_SUCCESSOR_HOPS
  ) {
    seen.add(threadId);
    const next = await readThreadId(path.join(dir, threadId));
    if (!THREAD_ID_PATTERN.test(next)) break;
    if (!(await hasRollout(sessions, threadId, budget))) break;
    if (
      !(await hasRollout(sessions, next, budget)) &&
      !(await hasRollout(archived, next, budget))
    ) {
      break;
    }
    threadId = next;
  }
  return threadId;
}

async function hasRollout(
  dir: string,
  threadId: string,
  budget: SessionScanBudget,
): Promise<boolean> {
  return findCodexRollout(dir, threadId, budget).then(
    (rollout) => rollout !== undefined,
    () => false,
  );
}

async function readThreadId(file: string): Promise<string> {
  let handle: FileHandle | undefined;
  try {
    handle = await open(
      file,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
    const stat = await handle.stat();
    if (!stat.isFile() || !isPrivate(stat)) return "";
    const buffer = Buffer.alloc(128);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    return buffer.toString("utf8", 0, bytesRead).trim();
  } catch {
    return "";
  } finally {
    await handle?.close();
  }
}

async function isPrivateDirectory(dir: string): Promise<boolean> {
  return lstat(dir).then(
    (stat) => stat.isDirectory() && isPrivate(stat),
    () => false,
  );
}

function isPrivate(stat: Stats): boolean {
  return stat.uid === process.getuid?.() && (stat.mode & 0o022) === 0;
}
