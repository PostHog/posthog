/** The parts of a feed entry that decide whether it continues the entry before it. */
export interface ThreadItemContinuationEntry {
    /** Who wrote the entry. Entries with different keys never group. */
    authorKey: string | number | null | undefined
    /** When the entry was written, as anything `Date` accepts. */
    createdAt: string | number | Date
}

/** Follow-ups within this many milliseconds of the entry before them group under its header. */
export const THREAD_ITEM_CONTINUATION_WINDOW_MS = 5 * 60 * 1000

/**
 * Whether a feed entry reads as a follow-up to the one before it, so it renders as a continuation row:
 * no avatar or header, and a gutter timestamp on hover. That holds when the same known author wrote both,
 * in order, within the window. Callers that need more conditions, such as a badge that must stay
 * visible, check them before calling.
 */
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
