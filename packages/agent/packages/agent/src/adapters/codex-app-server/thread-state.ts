import type { Dir } from "node:fs";
import { opendir } from "node:fs/promises";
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
  const codexHome = process.env.CODEX_HOME || path.join(os.homedir(), ".codex");
  const rollout = await findCodexRollout(
    path.join(codexHome, "sessions"),
    threadId,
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
