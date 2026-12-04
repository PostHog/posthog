import { useMemo } from 'react'

import { IconChat } from '@posthog/icons'
import { ItemSeparator } from '@posthog/quill'

import { TodayChatActionItems } from './TodayChatActionItems'
import { TodayHoverCardFact } from './TodayHoverCardFact'
import { TodayHoverCardHeader } from './TodayHoverCardHeader'
import { cardMenuParts } from './todayMenuParts'
import { TodayChatPreview } from './todayPreviewCards'
import { activityDetail } from './todayWorkItems'

export function TodayChatHoverCard({
    preview,
    onAction,
}: {
    preview: TodayChatPreview
    onAction: () => void
}): JSX.Element {
    const updated = activityDetail(preview.timestamp)
    const parts = useMemo(() => cardMenuParts(onAction), [onAction])
    return (
        <div className="flex flex-col" data-attr="today-chat-hover-card">
            <TodayHoverCardHeader icon={<IconChat className="text-muted-foreground" />} title={preview.title}>
                <TodayHoverCardFact label="Source">{preview.source}</TodayHoverCardFact>
                {updated && (
                    <TodayHoverCardFact label="Updated">
                        <span title={updated.title}>{updated.text}</span>
                    </TodayHoverCardFact>
                )}
            </TodayHoverCardHeader>
            <ItemSeparator className="my-0" />
            <div className="flex flex-col p-1">
                <TodayChatActionItems parts={parts} chatId={preview.chatId} dataAttrPrefix="today-chat-card" />
            </div>
        </div>
    )
}
