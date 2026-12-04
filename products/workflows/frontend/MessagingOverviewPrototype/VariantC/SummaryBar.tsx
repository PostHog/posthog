// PROTOTYPE (throwaway): one compact line of health and 30-day numbers, with an alerts badge.
import { IconCheckCircle, IconWarning } from '@posthog/icons'
import { LemonButton, LemonDropdown, Link } from '@posthog/lemon-ui'

import { KPIS, LINKS, REJECTION_TOTAL, REPUTATION, SENDER, TIER, formatNumber, percent } from '../prototypeData'

const ALERTS = [
    {
        title: `${REJECTION_TOTAL} code sends rejected in 7 days`,
        detail: 'Most went to addresses on your suppression list.',
        to: LINKS.transactionalLog,
    },
    {
        title: 'acme-app.example is waiting for DNS',
        detail: 'The DKIM record was not found yet.',
        to: LINKS.channels,
    },
]

function Stat({ label, value, hint }: { label: string; value: string; hint: string }): JSX.Element {
    return (
        <div className="flex min-w-32 flex-col px-3 py-2">
            <span className="text-[11px] font-semibold text-secondary">{label}</span>
            <span className="text-sm font-semibold">{value}</span>
            <span className="text-[11px] leading-tight text-tertiary">{hint}</span>
        </div>
    )
}

export function SummaryBar(): JSX.Element {
    const kpis = KPIS.all
    return (
        <div className="flex flex-wrap items-stretch divide-x rounded border bg-surface-primary">
            <div className="flex items-center gap-2 px-3 py-2">
                <IconCheckCircle className="text-success" />
                <div className="flex flex-col">
                    <span className="text-sm font-semibold">{SENDER.domain}</span>
                    <span className="text-[11px] text-tertiary">
                        {TIER.name} · {formatNumber(TIER.usedToday)}/{formatNumber(TIER.dailyLimit)} sent today
                    </span>
                </div>
            </div>
            <Stat label="Sent · 30d" value={formatNumber(kpis.sent)} hint="Handed to a mail server" />
            <Stat label="Delivered" value={percent(kpis.delivered, kpis.sent)} hint="Of sent, accepted by the inbox" />
            <Stat
                label="Opened"
                value={percent(kpis.opened, kpis.delivered)}
                hint="Of delivered, opened once or more"
            />
            <Stat label="Clicked" value={percent(kpis.clicked, kpis.delivered)} hint="Of delivered, a link clicked" />
            <Stat label="Bounced" value={`${REPUTATION.bounceRate}%`} hint="Refused by a mail server; keep under 2%" />
            <div className="ml-auto flex items-center px-2">
                <LemonDropdown
                    overlay={
                        <div className="flex max-w-80 flex-col gap-1 p-1">
                            {ALERTS.map((alert) => (
                                <Link
                                    key={alert.title}
                                    to={alert.to}
                                    subtle
                                    className="rounded p-2 hover:bg-surface-secondary"
                                >
                                    <div className="text-sm font-semibold text-primary">{alert.title}</div>
                                    <div className="text-xs text-secondary">{alert.detail}</div>
                                </Link>
                            ))}
                        </div>
                    }
                >
                    <LemonButton size="small" type="secondary" status="danger" icon={<IconWarning />}>
                        {ALERTS.length} alerts
                    </LemonButton>
                </LemonDropdown>
            </div>
        </div>
    )
}
