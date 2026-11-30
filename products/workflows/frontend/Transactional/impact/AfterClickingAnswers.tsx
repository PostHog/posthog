import { useActions, useValues } from 'kea'

import { LemonButton, LemonTag, Link } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { VERDICT_LABEL } from 'products/replay_vision/frontend/utils/observation'

import { AfterClickingNotice } from './AfterClickingNotice'
import {
    SCAN_QUESTION,
    SessionAnswer,
    SkipReason,
    afterClickingScanLogic,
    scanDisabledReason,
} from './afterClickingScanLogic'

const SKIP_REASONS: Record<SkipReason, string> = {
    skipped_limit: 'because too many scans were running at once.',
    skipped_quota: "because your organization's Replay vision credits for this period are used up.",
    skipped_scanner_limit: 'because this question reached its credit limit for this period.',
}

export function AfterClickingAnswers({
    answers,
    skipped,
    withoutAnswer,
    footnote,
}: {
    answers: SessionAnswer[]
    skipped: Partial<Record<SkipReason, string[]>>
    withoutAnswer: number
    footnote: string
}): JSX.Element {
    const { currentTeam } = useValues(afterClickingScanLogic)
    const { askToScan } = useActions(afterClickingScanLogic)
    const rest = skipped.skipped_limit ?? []

    return (
        <AfterClickingNotice title={SCAN_QUESTION}>
            {answers.map(({ sessionId, verdict, reasoning }) => (
                <div key={sessionId} className="flex flex-col gap-1 items-start border-t pt-2 w-full">
                    <LemonTag type={verdict === 'yes' ? 'highlight' : 'muted'}>{VERDICT_LABEL[verdict]}</LemonTag>
                    <span className="text-secondary text-sm whitespace-pre-wrap ph-no-capture">{reasoning}</span>
                    <Link to={urls.replaySingle(sessionId)} className="text-sm" data-attr="email-impact-watch">
                        Watch session
                    </Link>
                </div>
            ))}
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
            {withoutAnswer > 0 && (
                <span className="text-secondary text-sm">{`No answer for ${pluralize(withoutAnswer, 'session', 'sessions')}.`}</span>
            )}
            <span className="text-secondary text-sm">{footnote}</span>
        </AfterClickingNotice>
    )
}
