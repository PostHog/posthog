/** The parts of a feed entry that decide whether it continues the entry before it. */
export interface ThreadItemContinuationEntry {
    authorKey: string | number | null | undefined
    createdAt: string | number | Date
}

export const THREAD_ITEM_CONTINUATION_WINDOW_MS = 5 * 60 * 1000

/** A continuation row drops its avatar and header. Callers check their own extra conditions before calling. */
export function isThreadItemContinuation(
    previous: ThreadItemContinuationEntry | undefined,
    entry: ThreadItemContinuationEntry,
    windowMs: number = THREAD_ITEM_CONTINUATION_WINDOW_MS
): boolean {
    if (!previous || previous.authorKey == null || previous.authorKey !== entry.authorKey) {
        return false
    }
    const gap = new Date(entry.createdAt).getTime() - new Date(previous.createdAt).getTime()
    return gap >= 0 && gap < windowMs
}
