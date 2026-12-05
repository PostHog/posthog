import { useValues } from 'kea'

import { LemonBanner, LemonSkeleton } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'

import { workflowTrigger } from './messagingMetrics'
import { messagingPeekLogic } from './messagingPeekLogic'

const EXIT_LABELS: Record<string, string> = {
    exit_on_conversion: 'Leaves when they reach the goal',
    exit_on_trigger_not_matched: 'Leaves when they stop matching the trigger',
    exit_on_trigger_not_matched_or_conversion: 'Leaves when they reach the goal or stop matching the trigger',
    exit_only_at_end: 'Stays until the last step',
}

function Fact({ label, children }: { label: string; children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex flex-col gap-0.5">
            <dt className="text-xs text-secondary">{label}</dt>
            <dd className="m-0 text-sm">{children}</dd>
        </div>
    )
}

export function MessagingPeekAudience(): JSX.Element {
    const { workflow, workflowLoading } = useValues(messagingPeekLogic)

    if (!workflow) {
        return workflowLoading ? (
            <LemonSkeleton className="h-32" />
        ) : (
            <LemonBanner type="error">
                Couldn't load this message. Open it in the editor to see its audience.
            </LemonBanner>
        )
    }

    const trigger = workflowTrigger(workflow.trigger)
    const goalEvents = workflow.conversion?.events?.length ?? 0
    const goalConditions = workflow.conversion?.filters?.length ?? 0
    const goalWindow = workflow.conversion?.window ? `, within ${workflow.conversion.window}` : ''

    return (
        <dl
            className="m-0 grid gap-4 @min-[48rem]/main-content:grid-cols-2"
            data-attr="messaging-overview-peek-audience"
        >
            <Fact label="Who gets it">
                <span>{trigger?.label ?? 'No trigger set up yet'}</span>
                {trigger && trigger.eventNames.length > 0 && (
                    <span className="block text-xs text-secondary">{trigger.eventNames.join(', ')}</span>
                )}
            </Fact>
            <Fact label="When it sends">
                {workflow.schedules.length === 0 ? (
                    <span>
                        {trigger?.type === 'schedule' || trigger?.type === 'batch'
                            ? 'No schedule set up yet'
                            : trigger?.type === 'manual'
                              ? 'When someone runs it by hand'
                              : 'Each time it triggers'}
                    </span>
                ) : (
                    <ul className="m-0 flex list-none flex-col gap-1 p-0">
                        {workflow.schedules.map((schedule) => (
                            <li key={schedule.id} className="flex flex-wrap items-center gap-1">
                                <span>{schedule.next_run_at ? 'Next run' : 'No run planned'}</span>
                                {schedule.next_run_at && <TZLabel time={schedule.next_run_at} />}
                            </li>
                        ))}
                    </ul>
                )}
            </Fact>
            <Fact label="Goal">
                <span>
                    {goalEvents > 0
                        ? `${goalEvents === 1 ? '1 goal event' : `${goalEvents} goal events`}${goalWindow}`
                        : goalConditions > 0
                          ? `${goalConditions === 1 ? '1 property condition' : `${goalConditions} property conditions`}${goalWindow}`
                          : 'No goal set'}
                </span>
            </Fact>
            <Fact label="Leaving">
                <span>{EXIT_LABELS[workflow.exit_condition ?? ''] ?? 'Stays until the last step'}</span>
            </Fact>
        </dl>
    )
}
