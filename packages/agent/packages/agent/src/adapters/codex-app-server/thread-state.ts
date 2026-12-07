import { randomUUID } from "node:crypto";
import { mkdir, readdir, readFile, rename, writeFile } from "node:fs/promises";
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
  const suffix = `-${threadId}.jsonl`;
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
  await mkdir(dir, { recursive: true });
  const staging = path.join(dir, `.${sessionId}.${randomUUID()}`);
  await writeFile(staging, threadId);
  await rename(staging, path.join(dir, sessionId));
}

export async function resolveCodexSessionThread(
  home: string | undefined,
  sessionId: string,
): Promise<string> {
  const seen = new Set<string>();
  let threadId = sessionId;
  while (THREAD_ID_PATTERN.test(threadId) && !seen.has(threadId)) {
    seen.add(threadId);
    const next = await readFile(
      path.join(sessionThreadDir(home), threadId),
      "utf8",
    ).then(
      (text) => text.trim(),
      () => "",
    );
    if (!THREAD_ID_PATTERN.test(next)) break;
    threadId = next;
  }
  return threadId;
}
