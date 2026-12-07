import { BindLogic, useActions, useValues } from 'kea'
import { Suspense } from 'react'

import { IconExpand45, IconRewindPlay, IconX } from '@posthog/icons'
import { LemonButton, Spinner } from '@posthog/lemon-ui'

import { LemonDrawer } from 'lib/lemon-ui/LemonDrawer'
import { addProjectIdIfMissing } from 'lib/utils/kea-router'
import { lazyWithRetry } from 'lib/utils/retryImport'

import { codeEmailLogic } from '../../Transactional/code/codeEmailLogic'
import { transactionalEmailLogEntryLogic } from '../../Transactional/log/transactionalEmailLogEntryLogic'
import { workflowSceneLogic } from '../../Workflows/workflowSceneLogic'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { PeekTarget, isEditablePeek, messagingDrawerLogic, peekUrl } from './messagingDrawerLogic'

const BroadcastScene = lazyWithRetry(() =>
    import('../../Broadcasts/BroadcastScene').then((module) => ({ default: module.BroadcastScene }))
)
const WorkflowScene = lazyWithRetry(() =>
    import('../../Workflows/WorkflowScene').then((module) => ({ default: module.WorkflowScene }))
)
const CodeEmailScene = lazyWithRetry(() =>
    import('../../Transactional/code/CodeEmailScene').then((module) => ({ default: module.CodeEmailScene }))
)
const MessageTemplate = lazyWithRetry(() =>
    import('../../TemplateLibrary/MessageTemplate').then((module) => ({ default: module.MessageTemplate }))
)
const TransactionalEmailLogEntryScene = lazyWithRetry(() =>
    import('../../Transactional/log/TransactionalEmailLogEntryScene').then((module) => ({
        default: module.TransactionalEmailLogEntryScene,
    }))
)
const SessionRecordingPlayer = lazyWithRetry(() =>
    import('scenes/session-recordings/player/SessionRecordingPlayer').then((module) => ({
        default: module.SessionRecordingPlayer,
    }))
)

// Loads the editor logics, so it loads only with an editor.
const DrawerEditorWatcher = lazyWithRetry(() =>
    import('./DrawerEditorWatcher').then((module) => ({ default: module.DrawerEditorWatcher }))
)

const KIND_TITLES: Record<PeekTarget['kind'], string> = {
    broadcast: 'Broadcast',
    workflow: 'Workflow',
    code: 'Email sent from code',
    template: 'Transactional email',
    send: 'Email send',
    replay: 'Session replay',
}

function EmbeddedScene({ target }: { target: PeekTarget }): JSX.Element {
    switch (target.kind) {
        case 'broadcast':
            return <BroadcastScene id={target.id} />
        case 'code':
            return (
                <BindLogic logic={codeEmailLogic} props={{ id: target.id }}>
                    <CodeEmailScene />
                </BindLogic>
            )
        case 'template':
            return <MessageTemplate id={target.id} />
        case 'send':
            return (
                <BindLogic logic={transactionalEmailLogEntryLogic} props={{ messageId: target.id }}>
                    <TransactionalEmailLogEntryScene />
                </BindLogic>
            )
        case 'replay':
            return (
                <div className="h-[70vh]">
                    <SessionRecordingPlayer
                        sessionRecordingId={target.id}
                        playerKey={`messaging-hub-${target.id}`}
                        noBorder
                    />
                </div>
            )
        default:
            return (
                <WorkflowScene
                    id={target.id}
                    tab="workflow"
                    // Tabs switch in place, so the drawer stays on the hub.
                    onTabChange={(tab) =>
                        workflowSceneLogic({ id: target.id, tab: 'workflow' }).actions.setCurrentTab(tab)
                    }
                />
            )
    }
}

function HeaderIcon({ target }: { target: PeekTarget }): JSX.Element {
    if (target.kind === 'replay') {
        return <IconRewindPlay className="text-lg text-secondary" />
    }
    return (
        <MessagingKindIcon
            kind={target.kind === 'broadcast' ? 'broadcast' : target.kind === 'workflow' ? 'workflow' : 'transactional'}
            isCodeSend={target.kind === 'code'}
        />
    )
}

export function MessagingDrawer(): JSX.Element {
    const { peek, title } = useValues(messagingDrawerLogic)
    const { closePeek } = useActions(messagingDrawerLogic)
    const heading = title ?? (peek ? KIND_TITLES[peek.kind] : '')

    return (
        <LemonDrawer
            isOpen={!!peek}
            onClose={closePeek}
            width="75vw"
            simple
            aria-label={peek ? KIND_TITLES[peek.kind] : 'Details'}
            hideCloseButton
            className="max-w-[100vw] min-w-[min(40rem,100vw)]"
            data-attr="messaging-hub-drawer"
        >
            {peek && (
                <div className="flex h-full min-h-0 flex-col">
                    <header className="flex shrink-0 items-center gap-2 border-b bg-surface-primary px-3 py-2">
                        <HeaderIcon target={peek} />
                        <span className="ph-no-capture min-w-0 flex-1 truncate text-sm font-semibold" title={heading}>
                            {heading}
                        </span>
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={<IconExpand45 />}
                            to={addProjectIdIfMissing(peekUrl(peek))}
                            data-attr="messaging-hub-drawer-full-screen"
                        >
                            Open full screen
                        </LemonButton>
                        <LemonButton
                            size="small"
                            icon={<IconX />}
                            onClick={closePeek}
                            aria-label="Close"
                            tooltip="Close"
                            data-attr="messaging-hub-drawer-close"
                        />
                    </header>
                    <div className="@container/main-content relative min-h-0 flex-1 overflow-y-auto px-4 pb-6 pt-4">
                        <Suspense
                            fallback={
                                <div className="flex h-40 items-center justify-center">
                                    <Spinner />
                                </div>
                            }
                        >
                            <EmbeddedScene key={`${peek.kind}-${peek.id}`} target={peek} />
                            {isEditablePeek(peek) && (
                                <DrawerEditorWatcher
                                    key={`watcher-${peek.kind}-${peek.id}`}
                                    kind={peek.kind}
                                    id={peek.id}
                                />
                            )}
                        </Suspense>
                    </div>
                </div>
            )}
        </LemonDrawer>
    )
}
