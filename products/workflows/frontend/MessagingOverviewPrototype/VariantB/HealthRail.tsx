// PROTOTYPE (throwaway): the left rail of Variant B. Health first, then one list of every setup page.
import { IconArrowRight, IconCheckCircle, IconClock } from '@posthog/icons'
import { Link } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import { LINKS, REJECTIONS, REJECTION_TOTAL, REPUTATION, SENDING_DOMAINS, TIER, formatNumber } from '../prototypeData'

function RailSection({ title, children }: { title: string; children: React.ReactNode }): JSX.Element {
    return (
        <section className="flex flex-col gap-2 border-b px-3 py-3 last:border-b-0">
            <h4 className="m-0 text-xs font-semibold uppercase tracking-wide text-secondary">{title}</h4>
            {children}
        </section>
    )
}

const SETUP_LINKS = [
    { label: 'Channels', to: LINKS.channels, hint: 'Email domains, SMS, push and Slack' },
    { label: 'Opt-outs', to: LINKS.optOuts, hint: 'Who chose to stop which topics' },
    { label: 'Suppression list', to: LINKS.suppression, hint: 'Addresses PostHog stops sending to' },
    { label: 'Reputation', to: LINKS.reputation, hint: 'Bounces, complaints and limits' },
    { label: 'Settings', to: LINKS.settings, hint: 'Tracking, consent and UTM defaults' },
]

export function HealthRail(): JSX.Element {
    const usedPercent = Math.round((TIER.usedToday / TIER.dailyLimit) * 100)
    return (
        <aside className="rounded border bg-surface-primary @min-[56rem]/main-content:sticky @min-[56rem]/main-content:top-4">
            <RailSection title="Sending domains">
                <ul className="m-0 flex list-none flex-col gap-1.5 p-0">
                    {SENDING_DOMAINS.map((d) => (
                        <li key={d.domain} className="flex items-start gap-2 text-sm">
                            {d.status === 'verified' ? (
                                <IconCheckCircle className="mt-0.5 shrink-0 text-success" />
                            ) : (
                                <IconClock className="mt-0.5 shrink-0 text-warning" />
                            )}
                            <div className="min-w-0">
                                <div className="truncate font-medium">{d.domain}</div>
                                <div className="text-xs text-secondary">{d.note}</div>
                            </div>
                        </li>
                    ))}
                </ul>
            </RailSection>
            <RailSection title={`Sending allowance · ${TIER.name}`}>
                <div className="text-sm font-semibold">
                    {formatNumber(TIER.usedToday)} of {formatNumber(TIER.dailyLimit)} emails today
                </div>
                <LemonProgress percent={usedPercent} />
                <p className="m-0 text-xs text-secondary">{TIER.explanation}</p>
                <p className="m-0 text-xs text-tertiary">{TIER.nextReview}</p>
            </RailSection>
            <RailSection title="Reputation · 30 days">
                <div className="grid grid-cols-2 gap-2">
                    <div>
                        <div className="text-lg font-semibold">{REPUTATION.bounceRate}%</div>
                        <div className="text-xs text-secondary">
                            Bounce rate. A mail server refused the email. Keep under 2%.
                        </div>
                    </div>
                    <div>
                        <div className="text-lg font-semibold">{REPUTATION.complaintRate}%</div>
                        <div className="text-xs text-secondary">Spam complaints. Keep under 0.1%.</div>
                    </div>
                </div>
            </RailSection>
            <RailSection title={`Code-send rejections · ${REJECTION_TOTAL} in 7 days`}>
                <p className="m-0 text-xs text-secondary">API calls PostHog refused before sending, by reason.</p>
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {REJECTIONS.map((r) => (
                        <li key={r.code} className="text-xs">
                            <div className="flex items-center justify-between gap-2">
                                <code className="truncate">{r.code}</code>
                                <span className="font-semibold">{r.count}</span>
                            </div>
                            <div className="mt-0.5 h-1 rounded bg-surface-secondary">
                                <div
                                    className="h-1 rounded bg-warning"
                                    style={{ width: `${(r.count / REJECTION_TOTAL) * 100}%` }}
                                />
                            </div>
                            <div className="mt-0.5 text-secondary">{r.meaning}</div>
                        </li>
                    ))}
                </ul>
                <Link to={LINKS.transactionalLog} className="text-xs">
                    Open the transactional log
                </Link>
            </RailSection>
            <RailSection title="Setup">
                <ul className="m-0 flex list-none flex-col p-0">
                    {SETUP_LINKS.map((l) => (
                        <li key={l.label}>
                            <Link
                                to={l.to}
                                subtle
                                className="group -mx-1 flex items-center justify-between gap-2 rounded px-1 py-1 hover:bg-surface-secondary"
                            >
                                <div className="min-w-0">
                                    <div className="text-sm font-medium text-primary">{l.label}</div>
                                    <div className="truncate text-xs text-secondary">{l.hint}</div>
                                </div>
                                <IconArrowRight className="shrink-0 text-secondary group-hover:text-primary" />
                            </Link>
                        </li>
                    ))}
                </ul>
            </RailSection>
        </aside>
    )
}
