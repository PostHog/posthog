import { useActions, useValues } from 'kea'

import { LemonButton, LemonSkeleton, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { urls } from 'scenes/urls'

import type { TracePreviewMissingReasonApi } from 'products/ai_observability/frontend/generated/api.schemas'

import { RECENT_LLM_CHATS_DAYS, RecentLlmChat, recentLlmChatsLogic } from './recentLlmChatsLogic'

const MISSING_REASON_LABELS: Record<TracePreviewMissingReasonApi, string> = {
    too_large: 'Message too large to preview',
    timed_out: 'Message preview timed out',
}

function ChatMessage({ chat }: { chat: RecentLlmChat }): JSX.Element {
    if (chat.previewLoading) {
        return <LemonSkeleton className="h-4 w-3/4" />
    }
    if (chat.preview?.input) {
        // The message is the customer's own prompt. ph-no-capture keeps it out of autocapture, and ph-mask masks it
        // in session replay.
        return <div className="ph-no-capture ph-mask text-xs line-clamp-2 break-words">{chat.preview.input}</div>
    }
    const missingReason = chat.preview?.inputMissingReason
    return (
        <div className="text-xs text-muted truncate">
            {missingReason ? MISSING_REASON_LABELS[missingReason] : (chat.trace.name ?? 'No message to preview')}
        </div>
    )
}

export function RecentLlmChatsList({ personId }: { personId: string }): JSX.Element {
    const logic = recentLlmChatsLogic({ personId })
    const { chats, tracesFailed } = useValues(logic)
    const { loadRecentLlmChats, chatOpened } = useActions(logic)

    if (tracesFailed) {
        return (
            <div className="flex flex-col items-start gap-2">
                <div className="text-muted-alt text-xs">
                    Couldn't load LLM chats. Try again, and if it keeps happening contact support.
                </div>
                <LemonButton
                    type="secondary"
                    size="xsmall"
                    onClick={() => loadRecentLlmChats()}
                    data-attr="ticket-sidebar-llm-chats-retry"
                >
                    Try again
                </LemonButton>
            </div>
        )
    }
    if (chats === null) {
        return <LemonSkeleton repeat={3} className="h-12" />
    }
    if (chats.length === 0) {
        return (
            <div className="text-muted-alt text-xs">
                {`No LLM chats from this customer in the last ${RECENT_LLM_CHATS_DAYS} days`}
            </div>
        )
    }
    return (
        <ul className="m-0 flex list-none flex-col gap-2 p-0 max-h-96 overflow-auto">
            {chats.map((chat) => (
                <li key={chat.trace.id}>
                    <Link
                        to={urls.aiObservabilityTrace(chat.trace.id, { timestamp: chat.trace.createdAt })}
                        onClick={() => chatOpened(chat.trace)}
                        className="block p-2 rounded border border-primary hover:bg-accent-3000 transition-colors hover:border-secondary"
                        data-attr="ticket-sidebar-llm-chat"
                    >
                        <ChatMessage chat={chat} />
                        <div className="flex flex-wrap items-center gap-1 mt-1 text-xs text-muted-alt">
                            <TZLabel time={chat.trace.createdAt} />
                            {chat.trace.hasError && (
                                <LemonTag type="danger" size="small">
                                    Error
                                </LemonTag>
                            )}
                            {chat.trace.isSupportTrace && (
                                <Tooltip title="A support agent ran this chat while logged in as the customer.">
                                    <LemonTag size="small">Support login</LemonTag>
                                </Tooltip>
                            )}
                        </div>
                    </Link>
                </li>
            ))}
        </ul>
    )
}
