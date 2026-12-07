import { useEffect } from 'react'

import { useChatMessageScroller } from '@posthog/quill'

import { followEnd } from './chatEnd'

export function HogChatFollowSent({ sent }: { sent?: string }): null {
    const { scrollToEnd } = useChatMessageScroller()
    useEffect(() => {
        if (sent) {
            followEnd()
            scrollToEnd({ behavior: 'smooth' })
        }
    }, [sent, scrollToEnd])
    return null
}
