import { constants, createWriteStream } from "node:fs";
import { type FileHandle, open, realpath, stat } from "node:fs/promises";
import { basename, dirname, sep } from "node:path";
import { pipeline } from "node:stream/promises";
import {
  findCodexRollout,
  type SessionScanBudget,
  sessionScanBudget,
} from "./thread-state";

const MAX_ROLLOUT_RECORD_BYTES = 32 * 1024 * 1024;
const MAX_ROLLOUT_BYTES = 512 * 1024 * 1024;
const MAX_HISTORY_DEPTH = 32;
const THREAD_ID_PATTERN = /^[A-Za-z0-9-]{1,64}$/;

interface CopyContext {
  signal: AbortSignal;
  sessionsDir?: string;
  sessionScan: SessionScanBudget;
  bytes: number;
  seen: Set<string>;
  ordinal: number;
}

type RolloutEntry = {
  ordinal?: unknown;
  type?: unknown;
  payload?: Record<string, unknown>;
};

export async function writeRolloutWithoutReasoning(
  source: string,
  target: string,
  sourceThreadId: string,
  threadId: string,
  signal: AbortSignal,
): Promise<void> {
  const context: CopyContext = {
    signal,
    sessionsDir: sessionsRoot(source),
    sessionScan: sessionScanBudget(),
    bytes: 0,
    seen: new Set(),
    ordinal: 0,
  };
  await pipeline(
    () =>
      sanitizedRollout(
        { file: source },
        sourceThreadId,
        threadId,
        undefined,
        context,
      ),
    createWriteStream(target, { mode: 0o600, flags: "wx" }),
    { signal },
  );
}

async function* sanitizedRollout(
  rollout: { file: string; root?: string },
  ownerId: string,
  copyId: string | undefined,
  endByteOffset: number | undefined,
  context: CopyContext,
): AsyncGenerator<string> {
  if (context.seen.has(ownerId) || context.seen.size >= MAX_HISTORY_DEPTH) {
    throw new Error("Rollout history is too deep to copy");
  }
  context.seen.add(ownerId);
  const handle = await openRollout(rollout.file, rollout.root);
  const input = handle.createReadStream({
    signal: context.signal,
    start: 0,
    ...(endByteOffset === undefined ? {} : { end: endByteOffset - 1 }),
  });
  let owned = false;
  for await (const line of rolloutRecords(input, context)) {
    if (!line.trim()) continue;
    if (!owned) {
      const meta = sessionMetaOf(line, ownerId);
      if (!meta) throw new Error("Rollout does not belong to the thread");
      owned = true;
      const base = meta.payload?.history_base;
      if (copyId) yield record(standaloneSessionMeta(meta, copyId), context);
      if (base !== undefined && base !== null) {
        const { threadId, end } = parseHistoryBase(base);
        yield* sanitizedRollout(
          await findRollout(context, threadId),
          threadId,
          undefined,
          end,
          context,
        );
      }
      continue;
    }
    const kept = rolloutLineWithoutReasoning(line, ownerId, copyId);
    if (kept !== null) yield record(kept, context);
  }
  if (!owned) throw new Error("Rollout does not belong to the thread");
}

export async function openRollout(
  file: string,
  root?: string,
): Promise<FileHandle> {
  const handle = await open(
    file,
    constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
  );
  try {
    const opened = await handle.stat();
    if (!opened.isFile()) throw new Error("Rollout is not a regular file");
    if (root !== undefined) {
      const real = await realpath(file);
      const current = await stat(real);
      if (
        !real.startsWith(`${root}${sep}`) ||
        current.dev !== opened.dev ||
        current.ino !== opened.ino
      ) {
        throw new Error("Inherited rollout is outside the sessions folder");
      }
    }
    return handle;
  } catch (error) {
    await handle.close();
    throw error;
  }
}

function sessionsRoot(file: string): string | undefined {
  for (let dir = dirname(file); dir !== dirname(dir); dir = dirname(dir)) {
    if (basename(dir) === "sessions") return dir;
  }
  return undefined;
}

function parseHistoryBase(base: unknown): { threadId: string; end: number } {
  const { thread_id: threadId, end_byte_offset: end } = (base ?? {}) as {
    thread_id?: unknown;
    end_byte_offset?: unknown;
  };
  if (
    typeof threadId !== "string" ||
    !THREAD_ID_PATTERN.test(threadId) ||
    typeof end !== "number" ||
    !Number.isSafeInteger(end) ||
    end <= 0
  ) {
    throw new Error("Rollout has an invalid history base");
  }
  return { threadId, end };
}

async function findRollout(
  context: CopyContext,
  threadId: string,
): Promise<{ file: string; root: string }> {
  if (!context.sessionsDir) {
    throw new Error("Rollout is outside a sessions folder");
  }
  const file = await findCodexRollout(
    context.sessionsDir,
    threadId,
    context.sessionScan,
  );
  if (!file) throw new Error("Inherited rollout is missing");
  return { file, root: await realpath(context.sessionsDir) };
}

function record(entry: RolloutEntry, context: CopyContext): string {
  if (typeof entry.ordinal === "number") entry.ordinal = context.ordinal++;
  return `${JSON.stringify(entry)}\n`;
}

function standaloneSessionMeta(
  meta: RolloutEntry,
  copyId: string,
): RolloutEntry {
  const {
    history_base: _historyBase,
    forked_from_id: _forkedFromId,
    forked_from_ordinal_exclusive: _forkedFromOrdinal,
    ...payload
  } = meta.payload ?? {};
  return { ...meta, payload: { ...payload, id: copyId, session_id: copyId } };
}

async function* rolloutRecords(
  chunks: AsyncIterable<Buffer>,
  context: CopyContext,
): AsyncGenerator<string> {
  let parts: Buffer[] = [];
  let partBytes = 0;
  const hold = (part: Buffer) => {
    partBytes += part.length;
    if (partBytes > MAX_ROLLOUT_RECORD_BYTES) {
      throw new Error("Rollout record is too large to copy");
    }
    parts.push(part);
  };
  const take = () => {
    const record = Buffer.concat(parts).toString("utf8").replace(/\r$/, "");
    parts = [];
    partBytes = 0;
    return record;
  };
  for await (const chunk of chunks) {
    context.bytes += chunk.length;
    if (context.bytes > MAX_ROLLOUT_BYTES) {
      throw new Error("Rollout is too large to copy");
    }
    let start = 0;
    for (
      let end = chunk.indexOf(10);
      end !== -1;
      end = chunk.indexOf(10, start)
    ) {
      hold(chunk.subarray(start, end));
      yield take();
      start = end + 1;
    }
    hold(chunk.subarray(start));
  }
  if (partBytes > 0) yield take();
}

function sessionMetaOf(
  line: string,
  threadId: string,
): RolloutEntry | undefined {
  try {
    const entry = JSON.parse(line);
    return entry?.type === "session_meta" && entry.payload?.id === threadId
      ? entry
      : undefined;
  } catch {
    return undefined;
  }
}

function rolloutLineWithoutReasoning(
  line: string,
  ownerId: string,
  copyId: string | undefined,
): RolloutEntry | null {
  let entry: RolloutEntry | null;
  try {
    entry = JSON.parse(line);
  } catch {
    throw new Error("Invalid JSON in rollout");
  }
  if (!entry || typeof entry !== "object") {
    throw new Error("Invalid record in rollout");
  }
  if (entry.type === "response_item" && entry.payload?.type === "reasoning") {
    return null;
  }
  const payload = entry.payload;
  if (
    entry.type === "compacted" &&
    payload &&
    Array.isArray(payload.replacement_history)
  ) {
    const history: unknown[] = payload.replacement_history;
    const metadata = payload.replacement_history_metadata;
    if (Array.isArray(metadata) && metadata.length !== history.length) {
      throw new Error("Compacted history metadata does not match its items");
    }
    const kept = history.flatMap((item, index) =>
      (item as { type?: unknown } | null)?.type === "reasoning" ? [] : [index],
    );
    payload.replacement_history = kept.map((index) => history[index]);
    if (Array.isArray(metadata)) {
      payload.replacement_history_metadata = kept.map(
        (index) => metadata[index],
      );
    }
    return entry;
  }
  if (entry.type !== "session_meta" || !payload) return entry;
  if (!copyId || payload.id !== ownerId) return entry;
  payload.id = copyId;
  payload.session_id = copyId;
  return entry;
}
