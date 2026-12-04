// PROTOTYPE (throwaway): an email's content and its delivery timeline.
import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'

import { SENDER, SentEmail } from '../prototypeData'

export function EmailPreview({ email, compact = false }: { email: SentEmail; compact?: boolean }): JSX.Element {
    return (
        <div className={compact ? 'flex flex-col gap-4' : 'grid gap-4 @min-[48rem]/main-content:grid-cols-[3fr_2fr]'}>
            <div className="rounded border bg-surface-primary">
                <div className="border-b px-3 py-2 text-xs text-secondary">
                    <div>
                        <span className="font-semibold text-primary">From</span> {SENDER.fromAddress}
                    </div>
                    <div>
                        <span className="font-semibold text-primary">To</span> {email.recipient}
                    </div>
                    <div className="text-sm font-semibold text-primary mt-1">{email.subject}</div>
                </div>
                <div className="px-3 py-4 text-sm">
                    <p className="mb-3">{email.preview}</p>
                    <span className="inline-block rounded bg-[var(--color-product-workflows-light)] px-3 py-1.5 text-xs font-semibold text-white">
                        Get started
                    </span>
                    <p className="mt-4 text-xs text-tertiary">Acme App · 1 Example Street · Unsubscribe</p>
                </div>
            </div>
            <div>
                <div className="mb-2 text-xs font-semibold uppercase text-secondary">Delivery timeline</div>
                <ol className="m-0 flex list-none flex-col gap-0 p-0">
                    {email.timeline.map((step, index) => (
                        <li key={step.label} className="relative flex gap-3 pb-3">
                            <div className="flex flex-col items-center">
                                <span
                                    className={`mt-1 size-2.5 rounded-full ${
                                        step.tone === 'danger'
                                            ? 'bg-danger'
                                            : step.tone === 'warning'
                                              ? 'bg-warning'
                                              : 'bg-success'
                                    }`}
                                />
                                {index < email.timeline.length - 1 && <span className="mt-1 w-px flex-1 bg-border" />}
                            </div>
                            <div className="min-w-0">
                                <div className="text-sm font-medium">{step.label}</div>
                                <div className="text-xs text-secondary">
                                    <TZLabel time={dayjs().subtract(step.minutesAgo, 'minute')} />
                                </div>
                                {step.detail && <div className="text-xs text-secondary">{step.detail}</div>}
                            </div>
                        </li>
                    ))}
                    {email.status === 'sending' && (
                        <li className="flex gap-3 text-xs text-secondary">
                            <span className="mt-1 size-2.5 animate-pulse rounded-full bg-border-bold" />
                            Waiting for the recipient's mail server
                        </li>
                    )}
                </ol>
            </div>
        </div>
    )
}
