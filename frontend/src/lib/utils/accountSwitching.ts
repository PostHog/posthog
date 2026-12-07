import { combineUrl } from 'kea-router'

// pinned: URL search params that the account menu, bookmarks and the add-account flow link to
export const SWITCH_ACCOUNT_PARAM = 'switch_account'
export const ADD_ACCOUNT_PARAM = 'add_account'

export function switchAccountUrl(): string {
    return combineUrl('/login', { [SWITCH_ACCOUNT_PARAM]: true }).url
}

export function isSwitchAccountRequest(searchParams: Record<string, any>): boolean {
    return !!searchParams[SWITCH_ACCOUNT_PARAM]
}

// pinned: tabs of different builds talk over this channel, so a rename splits them until both reload
const ACCOUNT_CHANGE_CHANNEL = 'posthog-account-change'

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
