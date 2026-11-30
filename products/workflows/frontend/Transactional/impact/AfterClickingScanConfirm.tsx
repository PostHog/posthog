import { useActions } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'

import { formatCreditCount, formatCredits } from 'products/replay_vision/frontend/utils/credits'

import { AfterClickingNotice } from './AfterClickingNotice'
import { CreditsLeft, afterClickingScanLogic } from './afterClickingScanLogic'

function creditsLeftCopy(creditsLeft: CreditsLeft, credits: number): string | null {
    switch (creditsLeft.kind) {
        case 'loading':
            return "Checking your organization's credits…"
        case 'unavailable':
            return "Your organization's remaining credits couldn't load."
        case 'uncapped':
            return null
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
    const { startScan, cancelScan } = useActions(afterClickingScanLogic)
    const sessions = pluralize(sessionIds.length, 'session', 'sessions')
    const left = creditsLeftCopy(creditsLeft, credits)

    return (
        <AfterClickingNotice title={`Scan ${sessions}?`}>
            <span className="text-secondary text-sm">{`This scan costs at most ${formatCredits(credits)}.`}</span>
            {left && <span className="text-secondary text-sm">{left}</span>}
            <div className="flex gap-2">
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={() => startScan(sessionIds)}
                    data-attr="email-impact-scan-confirm"
                >
                    {`Scan ${sessions}`}
                </LemonButton>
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
