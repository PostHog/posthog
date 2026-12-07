import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import {
  type FileHandle,
  lstat,
  mkdir,
  open,
  readdir,
  rename,
  writeFile,
} from "node:fs/promises";
import os from "node:os";
import path from "node:path";

/**
 * Whether codex still holds the persisted rollout for `threadId` — written as
 * `CODEX_HOME/sessions/YYYY/MM/DD/rollout-<timestamp>-<threadId>.jsonl` — i.e.
 * whether `thread/resume` can restore the thread natively. Mirrors codex's own
 * CODEX_HOME resolution (env override, else ~/.codex).
 */
export async function hasCodexThreadState(threadId: string): Promise<boolean> {
  if (!threadId) return false;
  const sessionsDir = path.join(codexHome(), "sessions");
  const suffix = `-${await resolveCodexSessionThread(undefined, threadId)}.jsonl`;
  try {
    const entries = await readdir(sessionsDir, { recursive: true });
    return entries.some((entry) => {
      const name = path.basename(entry);
      return name.startsWith("rollout-") && name.endsWith(suffix);
    });
  } catch {
    return false;
  }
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
): Promise<void> {
  if (!THREAD_ID_PATTERN.test(sessionId) || !THREAD_ID_PATTERN.test(threadId)) {
    throw new Error("Invalid codex thread id");
  }
  const dir = sessionThreadDir(home);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  if (!(await isRealDirectory(dir))) {
    throw new Error("Successor folder is not a directory");
  }
  const staging = path.join(dir, `.${sessionId}.${randomUUID()}`);
  await writeFile(staging, threadId, { mode: 0o600 });
  await rename(staging, path.join(dir, sessionId));
}

export async function resolveCodexSessionThread(
  home: string | undefined,
  sessionId: string,
): Promise<string> {
  const dir = sessionThreadDir(home);
  if (!(await isRealDirectory(dir))) return sessionId;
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
    threadId = next;
  }
  return threadId;
}

async function readThreadId(file: string): Promise<string> {
  let handle: FileHandle | undefined;
  try {
    handle = await open(
      file,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
    if (!(await handle.stat()).isFile()) return "";
    const buffer = Buffer.alloc(128);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    return buffer.toString("utf8", 0, bytesRead).trim();
  } catch {
    return "";
  } finally {
    await handle?.close();
  }
}

async function isRealDirectory(dir: string): Promise<boolean> {
  return lstat(dir).then(
    (stat) => stat.isDirectory(),
    () => false,
  );
}
