import './hogWork.scss'

import { useMemo } from 'react'

import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'

import { QuillAssistantBubble, QuillHumanBubble } from 'products/posthog_ai/frontend/api/primitives'

import { ChatAttachment } from './ChatAttachment'
import { splitUserText } from './chatMarkdown'
import type { HogTaskAttemptApi } from './generated/api.schemas'
import { HogTaskReply } from './HogTaskReply'
import { HogTurnWork } from './HogTurnWork'
import { sentText } from './replica'
import { type RunMessage, readRunLog, readRunWork } from './runLog'
import { useRunStream } from './useRunStream'

const RUNNING = new Set(['queued', 'in_progress', 'started'])
const TASK_NOT_STARTED = 'This run has not started yet. It can take a few minutes. You can stop it and try again.'

export function HogTaskAttempt({
    project,
    hog,
    attempt,
    result,
    taskLive,
}: {
    project: number
    hog: string
    attempt: HogTaskAttemptApi
    result: string | null
    taskLive: boolean
}): JSX.Element {
    const running = taskLive && !attempt.finished_at && RUNNING.has(attempt.status)
    const stream = useRunStream(project, running ? attempt.task_id : undefined, running ? attempt.id : undefined)
    const streamed = stream.work
    const logged = useMemo(() => readRunWork(attempt.logs), [attempt.logs])
    const personText = attempt.followup_text === undefined ? attempt.followup : attempt.followup_text
    const agentText = attempt.followup_text === null ? attempt.followup : undefined
    const followup = personText?.trim() ? splitUserText(sentText(personText)) : undefined
    const loggedMessages = readRunLog(attempt.logs).messages.filter(
        (message) => message.text.trim() && !(message.fromUser && message.text.trim() === personText?.trim())
    )
    const messages: RunMessage[] = loggedMessages.some((message) => !message.fromUser)
        ? loggedMessages
        : [...loggedMessages, ...(attempt.reply?.trim() ? [{ fromUser: false, text: attempt.reply }] : [])]
    const shown = messages.filter((message) => message.fromUser || message.text.trim() !== result?.trim())
    return (
        <div className="HogsTaskTurn">
            {followup?.body && (
                <QuillHumanBubble>
                    <LazyLemonMarkdown disableImages="all" disableMentions>
                        {followup.body}
                    </LazyLemonMarkdown>
                </QuillHumanBubble>
            )}
            {followup?.attachments.length ? (
                <div className="HogsChatAttachments">
                    {followup.attachments.map((path) => (
                        <ChatAttachment key={path} hog={hog} path={path} />
                    ))}
                </div>
            ) : null}
            {agentText?.trim() && (
                <QuillAssistantBubble>
                    <HogTaskReply text={agentText} />
                </QuillAssistantBubble>
            )}
            <HogTurnWork
                work={running && streamed.items.length ? streamed : logged}
                live={running}
                stopped={attempt.status === 'cancelled'}
                failed={attempt.status === 'failed'}
                startedAt={attempt.started_at ?? undefined}
                finishedAt={attempt.finished_at ?? undefined}
                notStartedText={TASK_NOT_STARTED}
            />
            {shown.map((message, index) =>
                message.fromUser ? (
                    <QuillHumanBubble key={index}>
                        <LazyLemonMarkdown disableImages="all" disableMentions>
                            {message.text.trim()}
                        </LazyLemonMarkdown>
                    </QuillHumanBubble>
                ) : (
                    <QuillAssistantBubble key={index}>
                        <HogTaskReply text={message.text} />
                    </QuillAssistantBubble>
                )
            )}
        </div>
    )
}
