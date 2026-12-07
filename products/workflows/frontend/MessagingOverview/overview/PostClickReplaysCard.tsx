import { useActions, useValues } from 'kea'

import { IconChevronRight, IconLetter, IconRewindPlay } from '@posthog/icons'
import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'

import { messagingDrawerLogic } from '../drawer/messagingDrawerLogic'
import { messagingOverviewLogic } from '../messagingOverviewLogic'
import { PostClickSession, overviewCardsLogic } from './overviewCardsLogic'

function SessionRow({ session, name }: { session: PostClickSession; name: string | null }): JSX.Element {
    const { openPeek } = useActions(messagingDrawerLogic)
    const withRecording = session.hasRecording === true
    return (
        <li>
            <button
                type="button"
                className="group/session flex w-full cursor-pointer items-center gap-2.5 rounded-md px-1.5 py-1.5 text-left hover:bg-fill-button-tertiary-hover"
                onClick={() =>
                    withRecording
                        ? openPeek({ kind: 'replay', id: session.sessionId }, name ? `Replay after ${name}` : null)
                        : openPeek({ kind: 'send', id: session.messageId }, name)
                }
                data-attr={withRecording ? 'messaging-hub-post-click-replay' : 'messaging-hub-post-click-send'}
            >
                <span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-surface-secondary text-secondary">
                    {withRecording ? <IconRewindPlay /> : <IconLetter />}
                </span>
                <span className="ph-no-capture flex min-w-0 flex-1 flex-col leading-tight">
                    <span className="truncate text-sm font-medium">{name ?? 'Transactional email'}</span>
                    <span className="truncate text-xs text-tertiary">
                        <TZLabel time={session.firstPageviewAt} />
                        {withRecording ? null : session.hasRecording === false ? ', no recording' : ''}
                    </span>
                </span>
                <IconChevronRight className="shrink-0 text-tertiary opacity-0 group-hover/session:opacity-100" />
            </button>
        </li>
    )
}

/** Sessions that started from a link in a transactional email, when link tagging adds `ph_workflow_run` to the link. */
export function PostClickReplaysCard(): JSX.Element | null {
    const { postClick, postClickLoading } = useValues(overviewCardsLogic)
    const { loadPostClick } = useActions(overviewCardsLogic)
    const { overview } = useValues(messagingOverviewLogic)
    const { setSection } = useActions(messagingOverviewLogic)

    if (postClick?.status === 'hidden') {
        return null
    }
    const nameFor = (workflowId: string): string | null =>
        overview?.filter_options.find((option) => option.workflow_id === workflowId)?.name ?? null

    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-post-click"
        >
            <div className="flex flex-col">
                <h3 className="m-0 text-sm font-semibold">Post-click session replays</h3>
                <span className="text-xs text-secondary">
                    Sessions started from tagged links in transactional emails
                </span>
            </div>
            {postClick === null && postClickLoading ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-9 w-full" />
                    <LemonSkeleton className="h-9 w-full" />
                </div>
            ) : postClick === null || postClick.status === 'error' ? (
                <div className="flex flex-col items-start gap-2 text-xs text-secondary">
                    Sessions after a click aren't available right now.
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={loadPostClick}
                        data-attr="messaging-hub-post-click-retry"
                    >
                        Try again
                    </LemonButton>
                </div>
            ) : postClick.status === 'forbidden' ? (
                <span className="text-xs text-secondary">
                    You need access to query this project's data to see the sessions after a click.
                </span>
            ) : postClick.status === 'tagging_off' ? (
                <div className="flex flex-col items-start gap-2 text-xs text-secondary">
                    Link tagging is off, so a click can't be tied to the session it started. Turn it on to see them
                    here.
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={() => setSection('settings')}
                        data-attr="messaging-hub-post-click-settings"
                    >
                        Open settings
                    </LemonButton>
                </div>
            ) : postClick.sessions.length === 0 && postClick.hasMore ? (
                <span className="py-2 text-xs text-secondary">
                    No sessions found in the newest clicked sends. Older clicked sends in this range weren't checked.
                </span>
            ) : postClick.sessions.length === 0 ? (
                <span className="py-2 text-xs text-secondary">No post-click sessions in this range.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col p-0">
                    {postClick.sessions.map((session) => (
                        <SessionRow key={session.sessionId} session={session} name={nameFor(session.workflowId)} />
                    ))}
                </ul>
            )}
        </section>
    )
}
