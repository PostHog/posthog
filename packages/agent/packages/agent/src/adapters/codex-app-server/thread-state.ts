import { mkdir, readdir, readFile, writeFile } from "node:fs/promises";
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

function sessionThreadFile(sessionId: string): string {
  return path.join(
    codexHome(),
    "sessions",
    "posthog-thread-successors",
    sessionId,
  );
}

export async function recordCodexSessionThread(
  sessionId: string,
  threadId: string,
): Promise<void> {
  const file = sessionThreadFile(sessionId);
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, threadId);
}

export async function resolveCodexSessionThread(
  sessionId: string,
): Promise<string> {
  const threadId = await readFile(sessionThreadFile(sessionId), "utf8").then(
    (text) => text.trim(),
    () => "",
  );
  return threadId || sessionId;
}
