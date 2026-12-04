// PROTOTYPE (throwaway): sender, tier, bounce and rejection status in one row.
import { IconCheckCircle, IconWarning } from '@posthog/icons'
import { Link } from '@posthog/lemon-ui'

import { LINKS, REJECTION_TOTAL, REPUTATION, SENDER, TIER, formatNumber } from '../prototypeData'

interface Cell {
    label: string
    value: string
    tone: 'good' | 'warn'
    explanation: string
    link?: { to: string; label: string }
}

const CELLS: Cell[] = [
    {
        label: 'Sending domain',
        value: SENDER.domain,
        tone: 'good',
        explanation: 'Verified. Mail from this domain passes SPF, DKIM and DMARC checks.',
        link: { to: LINKS.channels, label: 'Channels' },
    },
    {
        label: `Daily limit · ${TIER.name}`,
        value: `${formatNumber(TIER.usedToday)} of ${formatNumber(TIER.dailyLimit)} today`,
        tone: 'good',
        explanation: `You can send ${formatNumber(TIER.dailyLimit - TIER.usedToday)} more emails today. The count resets at midnight UTC.`,
    },
    {
        label: 'Bounce rate · 30 days',
        value: `${REPUTATION.bounceRate}%`,
        tone: 'good',
        explanation: REPUTATION.bounceExplanation,
        link: { to: LINKS.reputation, label: 'Reputation' },
    },
    {
        label: 'Rejected code sends · 7 days',
        value: `${REJECTION_TOTAL} rejected`,
        tone: 'warn',
        explanation: 'API calls PostHog refused before sending, mostly to suppressed addresses.',
        link: { to: LINKS.transactionalLog, label: 'Open the log' },
    },
]

export function StatusStrip(): JSX.Element {
    return (
        <div className="grid grid-cols-1 overflow-hidden rounded border bg-surface-primary @min-[40rem]/main-content:grid-cols-2 @min-[72rem]/main-content:grid-cols-4">
            {CELLS.map((cell) => (
                <div
                    key={cell.label}
                    className={`flex flex-col gap-1 border-b p-3 @min-[72rem]/main-content:border-b-0 @min-[72rem]/main-content:border-r last:border-r-0 ${
                        cell.tone === 'warn' ? 'bg-warning-highlight' : ''
                    }`}
                >
                    <div className="flex items-center gap-1 text-xs font-semibold text-secondary">
                        {cell.tone === 'good' ? (
                            <IconCheckCircle className="text-success" />
                        ) : (
                            <IconWarning className="text-warning" />
                        )}
                        <span>{cell.label}</span>
                    </div>
                    <div className="text-base font-semibold">{cell.value}</div>
                    <div className="text-xs text-secondary">{cell.explanation}</div>
                    {cell.link && (
                        <Link to={cell.link.to} className="text-xs">
                            {cell.link.label}
                        </Link>
                    )}
                </div>
            ))}
        </div>
    )
}
