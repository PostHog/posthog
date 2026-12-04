// PROTOTYPE (throwaway): who a broadcast goes to, who it leaves out, and when it sends.
import { IconCalendar, IconCheckCircle, IconClock, IconPeople } from '@posthog/icons'

import { Message, audienceFor, formatNumber } from '../prototypeData'

export function AudienceTab({ message }: { message: Message }): JSX.Element {
    const audience = audienceFor(message)
    const excluded = audience.excluded.reduce((sum, e) => sum + e.count, 0)
    const reach = Math.max(0, audience.size - excluded)
    return (
        <div className="grid gap-6 @min-[48rem]/inspector:grid-cols-2" data-attr="messaging-audience">
            <section className="flex flex-col gap-3">
                <h3 className="m-0 flex items-center gap-2 text-sm font-semibold">
                    <IconPeople /> Audience
                </h3>
                <div className="rounded-lg border p-4">
                    <div className="text-xs text-secondary">Cohort</div>
                    <div className="text-base font-semibold">{audience.cohort}</div>
                    <div className="mt-3 flex items-baseline gap-2">
                        <span className="text-2xl font-semibold tabular-nums">{formatNumber(reach)}</span>
                        <span className="text-xs text-tertiary">of {formatNumber(audience.size)} people get it</span>
                    </div>
                    <div className="mt-2 flex h-2 overflow-hidden rounded bg-surface-secondary">
                        <span
                            className="bg-[#2563eb]"
                            style={{ width: `${(reach / Math.max(1, audience.size)) * 100}%` }}
                        />
                    </div>
                    <div className="mt-1 text-[11px] text-tertiary">
                        People in the cohort minus everyone we leave out below.
                    </div>
                </div>
                <ul className="m-0 flex list-none flex-col gap-1 p-0">
                    {audience.excluded.map((e) => (
                        <li
                            key={e.label}
                            className="flex items-center justify-between rounded border px-3 py-2 text-sm"
                        >
                            <span>{e.label}</span>
                            <span className="tabular-nums text-secondary">−{formatNumber(e.count)}</span>
                        </li>
                    ))}
                </ul>
            </section>
            <section className="flex flex-col gap-3">
                <h3 className="m-0 flex items-center gap-2 text-sm font-semibold">
                    <IconCalendar /> Schedule
                </h3>
                <ol className="m-0 flex list-none flex-col gap-2 p-0">
                    {audience.schedule.map((s) => (
                        <li key={s.label} className="flex items-start gap-3 rounded-lg border p-3">
                            <span className={`mt-0.5 text-lg ${s.done ? 'text-success' : 'text-secondary'}`}>
                                {s.done ? <IconCheckCircle /> : <IconClock />}
                            </span>
                            <span>
                                <span className="block text-sm font-medium">{s.label}</span>
                                <span className="block text-xs text-tertiary">{s.when}</span>
                            </span>
                        </li>
                    ))}
                </ol>
            </section>
        </div>
    )
}
