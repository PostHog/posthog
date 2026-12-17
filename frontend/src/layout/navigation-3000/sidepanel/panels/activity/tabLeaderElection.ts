// The fallback heartbeat is generous because browsers throttle timers in hidden tabs. A leader
// that beats late must not look dead to the other tabs, or two tabs would both act as leader.
const HEARTBEAT_INTERVAL_MS = 2000
const PEER_STALE_AFTER_MS = 10000

/**
 * Elects one leader among the open tabs of this origin that call this with the same `name`.
 * `onLeaderChange` runs when this tab gains or loses leadership. The returned function leaves the
 * election, and another tab takes over when this one was the leader.
 */
export function electTabLeader(name: string, onLeaderChange: (isLeader: boolean) => void): () => void {
    if (typeof navigator !== 'undefined' && navigator.locks) {
        return electWithWebLocks(name, onLeaderChange)
    }
    if (typeof BroadcastChannel !== 'undefined') {
        return electWithBroadcastChannel(name, onLeaderChange)
    }
    onLeaderChange(true)
    return () => {}
}

function electWithWebLocks(name: string, onLeaderChange: (isLeader: boolean) => void): () => void {
    const abortController = new AbortController()
    let releaseLock: (() => void) | null = null

    navigator.locks
        .request(name, { signal: abortController.signal }, () => {
            onLeaderChange(true)
            // The browser holds the lock until this promise settles. It also frees the lock when
            // the tab closes or crashes, which hands leadership to the next waiting tab.
            return new Promise<void>((resolve) => {
                releaseLock = resolve
            })
        })
        .catch(() => {
            // The request rejects with an AbortError when this tab leaves before it gets the lock.
        })

    return () => {
        abortController.abort()
        releaseLock?.()
    }
}

type ElectionMessage = { type: 'heartbeat' | 'leave'; id: string }

function electWithBroadcastChannel(name: string, onLeaderChange: (isLeader: boolean) => void): () => void {
    // The creation time comes first, so the oldest tab stays the leader when a new tab opens.
    const id = `${String(Date.now()).padStart(15, '0')}-${Math.random().toString(36).slice(2)}`
    const peers = new Map<string, number>()
    const channel = new BroadcastChannel(name)
    let isLeader = false

    const evaluate = (): void => {
        const now = Date.now()
        for (const [peerId, lastSeen] of peers) {
            if (now - lastSeen > PEER_STALE_AFTER_MS) {
                peers.delete(peerId)
            }
        }
        const leaderNow = [...peers.keys()].every((peerId) => id < peerId)
        if (leaderNow !== isLeader) {
            isLeader = leaderNow
            onLeaderChange(leaderNow)
        }
    }

    const leave = (): void => channel.postMessage({ type: 'leave', id } satisfies ElectionMessage)

    channel.onmessage = (event: MessageEvent<ElectionMessage>) => {
        if (event.data?.type === 'heartbeat') {
            peers.set(event.data.id, Date.now())
        } else if (event.data?.type === 'leave') {
            peers.delete(event.data.id)
            evaluate()
        }
    }

    // The first decision waits one interval, so this tab hears from the tabs that already run and
    // does not act as a second leader in between.
    channel.postMessage({ type: 'heartbeat', id } satisfies ElectionMessage)
    const interval = window.setInterval(() => {
        channel.postMessage({ type: 'heartbeat', id } satisfies ElectionMessage)
        evaluate()
    }, HEARTBEAT_INTERVAL_MS)
    window.addEventListener('pagehide', leave)

    return () => {
        window.clearInterval(interval)
        window.removeEventListener('pagehide', leave)
        leave()
        channel.close()
    }
}
