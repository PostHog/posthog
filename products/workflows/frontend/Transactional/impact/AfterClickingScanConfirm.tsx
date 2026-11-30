import { useActions } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'

import { formatCreditCount, formatCredits } from 'products/replay_vision/frontend/utils/credits'

import { AfterClickingNotice } from './AfterClickingNotice'
import { CreditsLeft, afterClickingScanLogic } from './afterClickingScanLogic'

const CHECKING = "Checking your organization's credits…"
const UNAVAILABLE = "Your organization's remaining credits couldn't load."

function creditsLeftCopy(creditsLeft: CreditsLeft, credits: number): string {
    switch (creditsLeft.kind) {
        case 'loading':
            return CHECKING
        case 'unavailable':
            return UNAVAILABLE
        case 'uncapped':
            return 'Your organization has no spend limit for Replay vision.'
        case 'left':
            return `Your organization has ${formatCreditCount(creditsLeft.credits)} left this period.${
                creditsLeft.credits < credits ? " Sessions past that aren't scanned." : ''
            }`
    }
}

export function AfterClickingScanConfirm({
    sessionIds,
    credits,
    creditsLeft,
}: {
    sessionIds: string[]
    credits: number
    creditsLeft: CreditsLeft
}): JSX.Element {
    const { startScan, cancelScan, loadQuota } = useActions(afterClickingScanLogic)
    const sessions = pluralize(sessionIds.length, 'session', 'sessions')

    return (
        <AfterClickingNotice title={`Scan ${sessions}?`}>
            <span className="text-secondary text-sm">{`This scan costs at most ${formatCredits(credits)}.`}</span>
            <span className="text-secondary text-sm">{creditsLeftCopy(creditsLeft, credits)}</span>
            <div className="flex gap-2">
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={() => startScan(sessionIds)}
                    disabledReason={
                        creditsLeft.kind === 'loading'
                            ? CHECKING
                            : creditsLeft.kind === 'unavailable'
                              ? UNAVAILABLE
                              : null
                    }
                    data-attr="email-impact-scan-confirm"
                >
                    {`Scan ${sessions}`}
                </LemonButton>
                {creditsLeft.kind === 'unavailable' && (
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => loadQuota()}
                        data-attr="email-impact-scan-reload-credits"
                    >
                        Reload credits
                    </LemonButton>
                )}
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => cancelScan()}
                    data-attr="email-impact-scan-cancel"
                >
                    Cancel
                </LemonButton>
            </div>
        </AfterClickingNotice>
    )
}
