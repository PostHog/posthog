import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'

import { SkipReason, SkippedSessions, afterClickingScanLogic, scanDisabledReason } from './afterClickingScanLogic'

const SKIP_REASONS: Record<SkipReason, string> = {
    skipped_limit: 'because too many scans were running at once.',
    skipped_quota: "because your organization's Replay vision credits for this period are used up.",
    skipped_scanner_limit: 'because this question reached its credit limit for this period.',
}

export function AfterClickingSkips({ skipped }: { skipped: SkippedSessions }): JSX.Element {
    const { currentTeam } = useValues(afterClickingScanLogic)
    const { askToScan } = useActions(afterClickingScanLogic)
    const rest = skipped.skipped_limit ?? []

    return (
        <>
            {(Object.keys(SKIP_REASONS) as SkipReason[]).map((reason) => {
                const count = skipped[reason]?.length ?? 0
                return count > 0 ? (
                    <span key={reason} className="text-secondary text-sm">
                        {`${pluralize(count, 'session', 'sessions')} ${count === 1 ? "wasn't" : "weren't"} scanned ${SKIP_REASONS[reason]}`}
                    </span>
                ) : null
            })}
            {rest.length > 0 && (
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => askToScan(rest)}
                    disabledReason={scanDisabledReason(currentTeam)}
                    data-attr="email-impact-scan-rest"
                >
                    {`Scan ${pluralize(rest.length, 'remaining session', 'remaining sessions')}`}
                </LemonButton>
            )}
        </>
    )
}
