// pinned: tabs of different builds talk over this channel, so a rename splits them until both reload
const ACCOUNT_CHANGE_CHANNEL = 'posthog-account-change'
// pinned: written before a form post that changes the account and read by the page the post lands on
const PENDING_ACCOUNT_CHANGE_KEY = 'posthog-account-change-pending'

// One channel per page, used to both send and listen, because a BroadcastChannel never receives its
// own messages. A separate listening instance would reload the tab that is already navigating away.
let channel: BroadcastChannel | null = null

function getChannel(): BroadcastChannel | null {
    if (typeof BroadcastChannel === 'undefined') {
        return null
    }
    channel ??= new BroadcastChannel(ACCOUNT_CHANGE_CHANNEL)
    return channel
}

export function broadcastAccountChange(): void {
    getChannel()?.postMessage('account_changed')
}

export function listenForAccountChange(onChange: () => void): () => void {
    const accountChannel = getChannel()
    if (!accountChannel) {
        return () => {}
    }

    accountChannel.addEventListener('message', onChange)
    return () => accountChannel.removeEventListener('message', onChange)
}

/** Broadcasts from the page that the next navigation of this tab loads, after the server changed the account. */
export function broadcastAccountChangeAfterNavigation(): void {
    try {
        sessionStorage.setItem(PENDING_ACCOUNT_CHANGE_KEY, '1')
    } catch {
        // Without storage the other tabs find out at their next request.
    }
}

export function broadcastPendingAccountChange(): void {
    try {
        if (sessionStorage.getItem(PENDING_ACCOUNT_CHANGE_KEY) === null) {
            return
        }
        sessionStorage.removeItem(PENDING_ACCOUNT_CHANGE_KEY)
    } catch {
        return
    }
    broadcastAccountChange()
}
