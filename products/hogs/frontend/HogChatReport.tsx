import './hogChatEvent.scss'

import { IconNewspaper } from '@posthog/icons'

import { QuillAssistantBubble, QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import type { HogChatEvent } from './hogChatEvent'
import { HogChatEventLabel } from './HogChatEventLabel'
import { HogShowDetails } from './HogShowDetails'

export function HogChatReport({
    id,
    event,
}: {
    id: string
    event: Extract<HogChatEvent, { kind: 'report' }>
}): JSX.Element {
    const { title, summary, details, url } = event
    return (
        <div className="HogsChatEvent HogsChatReport" data-attr="hogs-chat-report">
            <HogChatEventLabel icon={<IconNewspaper aria-hidden />} kind="Report" subject={title} to={url} />
            {summary && (
                <QuillAssistantBubble>
                    <p className="HogsChatReport__summary">{summary}</p>
                </QuillAssistantBubble>
            )}
            {details && (
                <HogShowDetails attr="hogs-report-details">
                    <QuillAssistantMarkdown content={details} id={`${id}-details`} />
                </HogShowDetails>
            )}
        </div>
    )
}
