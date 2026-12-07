import { useLayoutEffect, useRef, useState } from 'react'

import { IconArrowRight } from '@posthog/icons'
import { Button, useChatMessageScroller, useReducedMotion } from '@posthog/quill'

import { endViewport, useEndGap } from './chatEnd'
import { HogButtonCard } from './HogButtonCard'

export function HogChatLatestButton({ arrivals, far }: { arrivals: string[]; far: number }): JSX.Element {
    const { scrollToEnd } = useChatMessageScroller()
    const still = useReducedMotion()
    const gap = useEndGap()
    const seen = useRef(new Set<string>())
    const [unseen, setUnseen] = useState(0)
    useLayoutEffect(() => {
        const viewport = endViewport()
        if (!viewport) {
            return
        }
        const bottom = viewport.getBoundingClientRect().bottom + 1
        for (const id of arrivals) {
            const row = viewport.querySelector(`[data-message-id="${CSS.escape(id)}"]`)
            if (!row || row.getBoundingClientRect().bottom <= bottom) {
                seen.current.add(id)
            }
        }
        setUnseen(arrivals.filter((id) => !seen.current.has(id)).length)
    }, [arrivals, gap])
    const below = gap > 1
    const active = below && (unseen > 0 || gap > far)
    const dot = below && unseen > 0
    const card = dot
        ? `Jump to latest. ${unseen === 1 ? '1 new message' : `${unseen} new messages`} below.`
        : 'Jump to latest'
    return (
        <HogButtonCard card={card} inactive={!active}>
            <Button
                variant="outline"
                size="icon-lg"
                indicator={dot ? 'default' : undefined}
                aria-label="Jump to latest"
                aria-hidden={active ? undefined : true}
                tabIndex={active ? undefined : -1}
                data-attr="hogs-chat-latest"
                data-direction="end"
                data-active={active ? 'true' : 'false'}
                data-below={below || undefined}
                className="quill-chat-message-scroller__button HogsChatJump"
                onClick={(event) => {
                    if (active) {
                        event.currentTarget.blur()
                        scrollToEnd({ behavior: still ? 'auto' : 'smooth' })
                    }
                }}
            >
                <IconArrowRight className="rotate-90" />
            </Button>
        </HogButtonCard>
    )
}
