import './hogChatEvent.scss'

import { router } from 'kea-router'

import { Button, useChatMessageScroller, useChatMessageScrollerVisibility } from '@posthog/quill'

export function HogChatQuestionPill({ message, count }: { message: string; count: number }): JSX.Element {
    const { visibleMessageIds } = useChatMessageScrollerVisibility()
    const { scrollToMessage } = useChatMessageScroller()
    const seen = visibleMessageIds.includes(message)
    const show = (): void => {
        scrollToMessage(message, { align: 'center', behavior: 'smooth' })
        const { pathname } = router.values.location
        router.actions.replace(pathname, { ...router.values.searchParams, item: message })
    }
    return (
        <div className="HogsChatPillRow" data-seen={seen || undefined}>
            <Button
                size="sm"
                variant="outline"
                className="HogsChatJump HogsChatJump--pill"
                data-attr="hogs-chat-question-show"
                aria-hidden={seen || undefined}
                tabIndex={seen ? -1 : undefined}
                onClick={show}
            >
                <span className="HogsChatJump__dot" aria-hidden />
                {count > 1 ? `${count} items wait for you` : 'Waiting for you'}
            </Button>
        </div>
    )
}
