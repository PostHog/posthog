import { useActions, useValues } from 'kea'

import { IconExpand45, IconX } from '@posthog/icons'
import { LemonButton, LemonModal, LemonTag } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { LemonTabs } from 'lib/lemon-ui/LemonTabs'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { holdsMaskedSecret } from '../Workflows/workflowDuplication'
import { MessagingKindIcon } from './MessagingKindIcon'
import { KIND_LABELS, messageEditorHref, messageStatusLabels } from './messagingMetrics'
import { MessagingPeekAudience } from './MessagingPeekAudience'
import { MessagingPeekCode } from './MessagingPeekCode'
import { MessagingPeekTab, messagingPeekLogic } from './messagingPeekLogic'
import { MessagingPeekLogs } from './MessagingPeekLogs'
import { MessagingPeekOverview } from './MessagingPeekOverview'
import { MessagingPeekWorkflow } from './MessagingPeekWorkflow'

const TABS: { key: MessagingPeekTab; label: string }[] = [
    { key: 'overview', label: 'Overview' },
    { key: 'logs', label: 'Sent logs' },
    { key: 'workflow', label: 'Workflow' },
    { key: 'audience', label: 'Audience & schedule' },
    { key: 'code', label: 'Code & trigger' },
]

export function MessagingPeek(): JSX.Element {
    const { message, tab, workflow, duplicatingId } = useValues(messagingPeekLogic)
    const { closePeek, setPeekTab, duplicateMessage } = useActions(messagingPeekLogic)

    return (
        <LemonModal
            isOpen={!!message}
            onClose={closePeek}
            simple
            fullScreen
            hideCloseButton
            className="!border-0 !bg-transparent !shadow-none"
            data-attr="messaging-overview-peek"
        >
            {message && (
                <div className="relative flex h-full justify-center p-6">
                    <button
                        type="button"
                        aria-label="Close"
                        tabIndex={-1}
                        className="absolute inset-0 cursor-default"
                        onClick={closePeek}
                    />
                    <div className="relative flex w-full max-w-5xl items-start gap-2">
                        <div className="flex h-full min-w-0 flex-1 flex-col overflow-hidden rounded-lg border bg-surface-primary">
                            <header className="flex flex-wrap items-start gap-3 border-b p-4">
                                <MessagingKindIcon kind={message.kind} isCodeSend={message.is_code_send} />
                                <div className="flex min-w-0 flex-1 flex-col gap-1">
                                    <h2 className="m-0 truncate text-lg font-semibold">{message.name}</h2>
                                    <div className="flex flex-wrap items-center gap-1">
                                        <LemonTag size="small">{KIND_LABELS[message.kind]}</LemonTag>
                                        {message.is_code_send && (
                                            <LemonTag size="small" type="highlight">
                                                Code send
                                            </LemonTag>
                                        )}
                                        {messageStatusLabels(message).map((label) => (
                                            <LemonTag key={label} size="small" type="muted">
                                                {label}
                                            </LemonTag>
                                        ))}
                                        {message.needs_attention && (
                                            <LemonTag size="small" type="warning">
                                                Needs attention
                                            </LemonTag>
                                        )}
                                    </div>
                                </div>
                                <div className="flex flex-wrap gap-2">
                                    <AccessControlAction
                                        resourceType={AccessControlResourceType.Workflow}
                                        minAccessLevel={AccessControlLevel.Editor}
                                    >
                                        <LemonButton
                                            type="secondary"
                                            size="small"
                                            onClick={duplicateMessage}
                                            loading={duplicatingId === message.workflow_id}
                                            disabledReason={
                                                message.is_code_send
                                                    ? 'Code sends are set up from code. Create a new one from its page.'
                                                    : message.kind === 'broadcast'
                                                      ? 'Open the broadcast to send it again.'
                                                      : message.kind === 'transactional'
                                                        ? 'A transactional email needs its own template. Create a new one from Transactional.'
                                                        : !workflow
                                                          ? 'Loading the message'
                                                          : holdsMaskedSecret(workflow)
                                                            ? "This message stores secrets, such as webhook headers, that a copy can't carry over."
                                                            : workflow.schedules.length > 0 || workflow.draft
                                                              ? "A copy can't carry over this message's schedule or unpublished changes."
                                                              : duplicatingId && duplicatingId !== message.workflow_id
                                                                ? 'Another message is still being copied.'
                                                                : undefined
                                            }
                                            data-attr="messaging-overview-peek-duplicate"
                                        >
                                            Duplicate
                                        </LemonButton>
                                    </AccessControlAction>
                                    <LemonButton
                                        type="primary"
                                        size="small"
                                        to={messageEditorHref(message)}
                                        data-attr="messaging-overview-peek-open-editor"
                                    >
                                        Open in editor
                                    </LemonButton>
                                </div>
                            </header>
                            <LemonTabs<MessagingPeekTab>
                                activeKey={tab}
                                onChange={setPeekTab}
                                className="px-4"
                                data-attr="messaging-overview-peek-tabs"
                                tabs={TABS.map(({ key, label }) => ({ key, label }))}
                            />
                            <div className="min-h-0 flex-1 overflow-y-auto p-4">
                                {tab === 'overview' ? (
                                    <MessagingPeekOverview message={message} />
                                ) : tab === 'logs' ? (
                                    <MessagingPeekLogs />
                                ) : tab === 'workflow' ? (
                                    <MessagingPeekWorkflow />
                                ) : tab === 'audience' ? (
                                    <MessagingPeekAudience />
                                ) : (
                                    <MessagingPeekCode message={message} />
                                )}
                            </div>
                        </div>
                        <div className="flex flex-col gap-2">
                            <LemonButton
                                type="secondary"
                                icon={<IconX />}
                                className="rounded-full bg-surface-primary"
                                onClick={closePeek}
                                tooltip="Close"
                                aria-label="Close"
                                data-attr="messaging-overview-peek-close"
                            />
                            <LemonButton
                                type="secondary"
                                icon={<IconExpand45 />}
                                className="rounded-full bg-surface-primary"
                                to={messageEditorHref(message)}
                                tooltip="Open in editor"
                                aria-label="Open in editor"
                                data-attr="messaging-overview-peek-expand"
                            />
                        </div>
                    </div>
                </div>
            )}
        </LemonModal>
    )
}
