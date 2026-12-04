// PROTOTYPE (throwaway): a message opens in a floating Peek window over the dashboard, like a peeked browser tab.
// Escape or a click on the dimmed page closes it; the round buttons outside the window close or open full page.
import { useEffect } from 'react'

import { IconCopy, IconExpand45, IconExternal, IconX } from '@posthog/icons'
import { LemonButton, LemonTabs, LemonTag, Link } from '@posthog/lemon-ui'

import { STATUS_LABEL, TIMEFRAME_LABEL, editorLink } from '../prototypeData'
import { MessageBadges, TypeIcon } from '../shared/MessageBadges'
import { PeekTab, usePrototypeState } from '../shared/PrototypeState'
import { AudienceTab } from './AudienceTab'
import { CodeTab } from './CodeTab'
import { OverviewTab } from './OverviewTab'
import { SentLogsTab } from './SentLogsTab'
import { WorkflowTab } from './WorkflowTab'

const roundButton =
    'flex size-9 cursor-pointer items-center justify-center rounded-full bg-[#1d1f27]/80 text-lg text-white shadow-lg ring-1 ring-white/20 backdrop-blur hover:bg-[#1d1f27]'

export function PeekOverlay(): JSX.Element | null {
    const { peek, closePeek, setPeekTab, timeframe, duplicate } = usePrototypeState()
    useEffect(() => {
        const onKey = (event: KeyboardEvent): void => {
            if (event.key === 'Escape') {
                closePeek()
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    }, [closePeek])
    useEffect(() => {
        if (!peek) {
            return
        }
        const previous = document.body.style.overflow
        document.body.style.overflow = 'hidden'
        return () => {
            document.body.style.overflow = previous
        }
    }, [peek])

    if (!peek) {
        return null
    }
    const { message, tab } = peek
    const tabs: { key: PeekTab; label: string; content: JSX.Element }[] = [
        { key: 'overview', label: 'Overview', content: <OverviewTab message={message} /> },
        { key: 'logs', label: 'Sent logs', content: <SentLogsTab message={message} /> },
        ...(message.source === 'workflow'
            ? [{ key: 'flow' as PeekTab, label: 'Workflow', content: <WorkflowTab message={message} /> }]
            : []),
        ...(message.source === 'broadcast'
            ? [{ key: 'audience' as PeekTab, label: 'Audience & schedule', content: <AudienceTab message={message} /> }]
            : []),
        ...(message.source === 'transactional'
            ? [{ key: 'code' as PeekTab, label: 'Code & trigger', content: <CodeTab message={message} /> }]
            : []),
    ]
    const active = tabs.find((t) => t.key === tab) ?? tabs[0]

    return (
        <div className="fixed inset-0 z-[1100] flex items-center justify-center" data-attr="messaging-peek">
            <div className="absolute inset-0 bg-black/40 backdrop-blur-[2px]" onClick={closePeek} aria-hidden />
            <div className="relative flex h-[86vh] w-[84vw] max-w-[1160px] flex-col">
                <div className="absolute -right-12 top-0 flex flex-col gap-2">
                    <button
                        type="button"
                        className={roundButton}
                        onClick={closePeek}
                        aria-label="Close"
                        title="Close (Esc)"
                    >
                        <IconX />
                    </button>
                    <Link
                        className={roundButton}
                        to={editorLink(message)}
                        aria-label="Open full page"
                        title="Open full page"
                    >
                        <IconExpand45 />
                    </Link>
                </div>
                <div
                    role="dialog"
                    aria-label={message.name}
                    className="flex h-full flex-col overflow-hidden rounded-xl border bg-surface-primary shadow-[0_24px_80px_rgba(0,0,0,0.35)]"
                >
                    <header className="flex flex-col gap-2 border-b px-6 pt-5">
                        <div className="flex items-start gap-3">
                            <TypeIcon message={message} size="lg" />
                            <div className="min-w-0 flex-1">
                                <div className="flex flex-wrap items-center gap-2">
                                    <h2 className="m-0 text-xl font-semibold leading-tight">{message.name}</h2>
                                    <LemonTag size="small" type={message.group === 'draft' ? 'muted' : 'success'}>
                                        {STATUS_LABEL[message.group]}
                                    </LemonTag>
                                </div>
                                <div className="mt-0.5 text-xs text-secondary">
                                    {message.sourceName}
                                    {message.schedule ? ` · ${message.schedule}` : ''} · Stats for the{' '}
                                    {TIMEFRAME_LABEL[timeframe]} against the period before
                                </div>
                                <div className="mt-1.5">
                                    <MessageBadges message={message} />
                                </div>
                            </div>
                            <div className="flex shrink-0 gap-2">
                                <LemonButton
                                    type="secondary"
                                    size="small"
                                    icon={<IconCopy />}
                                    onClick={() => duplicate(message)}
                                    data-attr="messaging-duplicate"
                                >
                                    Duplicate
                                </LemonButton>
                                <LemonButton
                                    type="primary"
                                    size="small"
                                    icon={<IconExternal />}
                                    to={editorLink(message)}
                                >
                                    Open in editor
                                </LemonButton>
                            </div>
                        </div>
                        <LemonTabs<PeekTab>
                            activeKey={active.key}
                            onChange={setPeekTab}
                            tabs={tabs.map((t) => ({ key: t.key, label: t.label }))}
                            barClassName="mb-0"
                            data-attr="messaging-peek-tabs"
                        />
                    </header>
                    <div className="@container/inspector min-h-0 flex-1 overflow-y-auto px-6 py-5">
                        {active.content}
                    </div>
                </div>
            </div>
        </div>
    )
}
