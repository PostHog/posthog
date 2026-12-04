// PROTOTYPE (throwaway): one condensed card for every sender, email domains and push credentials together.
import { IconCheckCircle, IconPlus } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import { LINKS, SENDER_HEALTH, formatNumber } from '../prototypeData'

function Row({ name, detail }: { name: string; detail: string }): JSX.Element {
    return (
        <div className="flex items-start gap-1.5 text-xs" title={detail}>
            <IconCheckCircle className="mt-0.5 shrink-0 text-success" />
            <div className="min-w-0">
                <div className="truncate font-medium">{name}</div>
                <div className="truncate text-tertiary">{detail}</div>
            </div>
        </div>
    )
}

export function SenderCard({ bordered = true }: { bordered?: boolean }): JSX.Element {
    const used = SENDER_HEALTH.usedToday / SENDER_HEALTH.dailyLimit
    return (
        <section
            className={`flex h-full flex-col gap-3 ${bordered ? 'rounded-lg border bg-surface-primary p-4' : ''}`}
            data-attr="messaging-sender-card"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Senders</h3>
                <LemonTag type="success" size="small">
                    {SENDER_HEALTH.status}
                </LemonTag>
                <LemonButton size="xsmall" type="tertiary" icon={<IconPlus />} to={LINKS.senders} className="ml-auto">
                    Add sender
                </LemonButton>
            </div>
            <div>
                <div className="flex items-baseline justify-between text-xs">
                    <span className="font-medium">{SENDER_HEALTH.tier} email limit</span>
                    <span className="tabular-nums text-secondary">
                        {formatNumber(SENDER_HEALTH.usedToday)} / {formatNumber(SENDER_HEALTH.dailyLimit)} today
                    </span>
                </div>
                <LemonProgress percent={used * 100} className="mt-1" />
                <p className="m-0 mt-1 text-[11px] text-tertiary">{SENDER_HEALTH.tierExplanation}</p>
            </div>
            <div className="grid grid-cols-2 gap-2">
                <div className="rounded bg-surface-secondary p-2">
                    <div className="text-[11px] text-secondary">Bounce rate</div>
                    <div className="text-base font-semibold tabular-nums">{SENDER_HEALTH.bounceRate}%</div>
                    <div className="text-[11px] text-tertiary">Emails the inbox refused. Keep it under 2%.</div>
                </div>
                <div className="rounded bg-surface-secondary p-2">
                    <div className="text-[11px] text-secondary">Rejected</div>
                    <div className="text-base font-semibold tabular-nums">{SENDER_HEALTH.rejectRate}%</div>
                    <div className="text-[11px] text-tertiary">Sends we stopped, like unsubscribed people.</div>
                </div>
            </div>
            <div className="grid grid-cols-2 gap-3">
                <div className="flex min-w-0 flex-col gap-1.5">
                    <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Email</div>
                    {SENDER_HEALTH.email.map((d) => (
                        <Row key={d.name} name={d.name} detail={d.detail} />
                    ))}
                </div>
                <div className="flex min-w-0 flex-col gap-1.5">
                    <div className="text-[11px] font-semibold uppercase tracking-wide text-tertiary">Push</div>
                    {SENDER_HEALTH.push.map((d) => (
                        <Row key={d.name} name={d.name} detail={d.detail} />
                    ))}
                </div>
            </div>
        </section>
    )
}
