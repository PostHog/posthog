import './hogChatEvent.scss'

import { IconCheckCircle, IconListCheck } from '@posthog/icons'

import { QuillAssistantBubble, QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import type { HogChatEvent } from './hogChatEvent'
import { HogChatEventLabel } from './HogChatEventLabel'
import { hogUrl } from './hogSections'

const kinds: Record<string, string> = { Done: 'Task done', NeedsYou: 'Task needs you' }

export function HogChatResult({
    id,
    hog,
    event,
}: {
    id: string
    hog: string
    event: Extract<HogChatEvent, { kind: 'result' }>
}): JSX.Element {
    const { title, summary, task } = event
    const done = task?.column === 'Done'
    return (
        <div className="HogsChatEvent">
            <HogChatEventLabel
                icon={done ? <IconCheckCircle aria-hidden /> : <IconListCheck aria-hidden />}
                kind={(task && kinds[task.column]) || 'Task update'}
                subject={title}
                to={task ? hogUrl(hog, 'tasks', task.id) : undefined}
            />
            {summary && (
                <QuillAssistantBubble>
                    <QuillAssistantMarkdown content={summary} id={id} />
                </QuillAssistantBubble>
            )}
        </div>
    )
}
