import { useActions, useValues } from 'kea'

import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { pluralize } from 'lib/utils/strings'

import { AfterClickingAnswers } from './AfterClickingAnswers'
import { AfterClickingNotice } from './AfterClickingNotice'
import { AfterClickingScanConfirm } from './AfterClickingScanConfirm'
import { SCAN_QUESTION, afterClickingScanLogic, scanDisabledReason } from './afterClickingScanLogic'
import { AfterClickingSkips } from './AfterClickingSkips'

const RECENT_SESSIONS_WAIT = "Sessions from the last day aren't scanned yet, because they may still be recording."

function watchedSessions(count: number, hasMore: boolean): string {
    return hasMore
        ? `${count} of the ${pluralize(count, 'session', 'sessions', false)}`
        : `the ${pluralize(count, 'session', 'sessions')}`
}

export function AfterClickingScanPanel(): JSX.Element {
    const { scanState: state, sessionIds, currentTeam } = useValues(afterClickingScanLogic)
    const { loadSessions, askToScan, scanSessions } = useActions(afterClickingScanLogic)
    const scanButton = (label: string, onClick: () => void): JSX.Element => (
        <LemonButton
            type="primary"
            size="small"
            onClick={onClick}
            disabledReason={scanDisabledReason(currentTeam)}
            data-attr="email-impact-scan"
        >
            {label}
        </LemonButton>
    )

    switch (state.kind) {
        case 'loading-sessions':
            return <LemonSkeleton className="h-24" />
        case 'sessions-error':
            return (
                <AfterClickingNotice title="The sessions from this email couldn't load">
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => loadSessions()}
                        data-attr="email-impact-sessions-retry"
                    >
                        Try again
                    </LemonButton>
                </AfterClickingNotice>
            )
        case 'no-sessions':
            return (
                <AfterClickingNotice title="No sessions to scan yet">
                    <span className="text-secondary text-sm">Sessions show up here a day after they start.</span>
                </AfterClickingNotice>
            )
        case 'ready':
            return (
                <AfterClickingNotice title="Ask Replay vision about these sessions">
                    <span className="text-secondary text-sm">
                        Replay vision watches {watchedSessions(state.sessionCount, state.hasMore)} people started from
                        this email and answers one question for each: {SCAN_QUESTION} Each session it scans uses Replay
                        vision credits. {RECENT_SESSIONS_WAIT}
                    </span>
                    {scanButton('Scan sessions', () => askToScan(sessionIds))}
                </AfterClickingNotice>
            )
        case 'confirm':
            return <AfterClickingScanConfirm {...state} />
        case 'scanning':
            return (
                <AfterClickingNotice title="Scanning sessions">
                    <LemonProgress className="self-stretch" percent={(state.done / Math.max(state.total, 1)) * 100} />
                    <span className="text-secondary text-sm">
                        {`${state.done} of ${pluralize(state.total, 'session', 'sessions')} scanned`}
                    </span>
                </AfterClickingNotice>
            )
        case 'finished':
            return <AfterClickingAnswers {...state} footnote={RECENT_SESSIONS_WAIT} />
        case 'scan-error':
            return (
                <AfterClickingNotice title="The scan didn't finish">
                    <span className="text-secondary text-sm">{state.message}</span>
                    {scanButton('Try again', () => scanSessions())}
                </AfterClickingNotice>
            )
        case 'every-session-failed':
            return (
                <AfterClickingNotice title="The scan returned no answers">
                    <span className="text-secondary text-sm">
                        {`Replay vision couldn't scan ${pluralize(state.failed, 'session', 'sessions')}.`}
                    </span>
                    <AfterClickingSkips skipped={state.skipped} />
                </AfterClickingNotice>
            )
    }
}
