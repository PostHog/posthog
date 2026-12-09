import { IconCheckCircle, IconQuestion, IconWarning } from '@posthog/icons'
import { Spinner } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'
import { capitalizeFirstLetter, pluralize } from 'lib/utils/strings'

import {
    type ExposureChecksState,
    type ListedHealthCheck,
    healthCheckOutcomeCounts,
    healthOverviewVerdict,
} from './healthPanelChecks'
import { type HealthPanelFinding, healthIssues, healthNotes } from './healthPanelFindings'
import { type HealthPanelSelection, healthFindingKey } from './healthPanelSelection'

export function HealthOverviewDetail({
    checks,
    findings,
    checksLoading,
    exposureChecks,
    onOpen,
}: {
    checks: ListedHealthCheck[]
    findings: HealthPanelFinding[]
    checksLoading: boolean
    exposureChecks: ExposureChecksState
    onOpen: (target: HealthPanelSelection) => void
}): JSX.Element {
    const issues = healthIssues(findings)
    const verdict = healthOverviewVerdict(findings, checks)
    const isCritical = issues.some(({ severity }) => severity === 'critical')
    const counts: { key: string; count: number; label: string; target: HealthPanelSelection }[] = [
        ...[
            { key: 'issues', items: issues, noun: 'issue' },
            { key: 'notes', items: healthNotes(findings), noun: 'note' },
        ].flatMap(({ key, items, noun }) =>
            items.length > 0
                ? [
                      {
                          key,
                          count: items.length,
                          label: capitalizeFirstLetter(pluralize(items.length, noun, undefined, false)),
                          target: { kind: 'finding' as const, key: healthFindingKey(items[0]) },
                      },
                  ]
                : []
        ),
        ...healthCheckOutcomeCounts(checks).flatMap(({ status, count, label }) => {
            const first = checks.find((check) => check.status === status)
            return first
                ? [
                      {
                          key: status,
                          count,
                          label: capitalizeFirstLetter(label),
                          target: { kind: 'check' as const, key: first.key },
                      },
                  ]
                : []
        }),
    ]

    // The exposure checks report after the other checks, so "no issues" holds only once they have answered too.
    if (checksLoading || exposureChecks === 'pending') {
        return (
            // pinned: `data-attr` value, so renaming it breaks autocapture insights
            <div className="flex items-center gap-2 text-secondary" data-attr="experiment-health-summary-detail">
                <Spinner />
                <span>Running health checks</span>
            </div>
        )
    }

    return (
        // pinned: `data-attr` value, so renaming it breaks autocapture insights
        <div className="flex max-w-3xl flex-col gap-6" data-attr="experiment-health-summary-detail">
            <div className="flex items-center gap-4">
                <span
                    className={cn(
                        'flex size-12 shrink-0 items-center justify-center rounded-full text-3xl',
                        verdict === 'no_issues'
                            ? 'bg-fill-success-highlight text-success'
                            : verdict === 'not_checked'
                              ? 'bg-surface-secondary text-secondary'
                              : isCritical
                                ? 'bg-danger-highlight text-danger'
                                : 'bg-fill-warning-highlight text-warning'
                    )}
                >
                    {verdict === 'issues' ? (
                        <IconWarning />
                    ) : verdict === 'not_checked' ? (
                        <IconQuestion />
                    ) : (
                        <IconCheckCircle />
                    )}
                </span>
                <div className="flex min-w-0 flex-col gap-1">
                    <h3 className="m-0 text-xl font-semibold">
                        {verdict === 'issues'
                            ? `${pluralize(issues.length, 'issue')} found`
                            : verdict === 'not_checked'
                              ? "Couldn't run the checks"
                              : 'No issues found'}
                    </h3>
                    {exposureChecks === 'missing' && (
                        <p className="m-0 text-secondary">
                            The exposure checks couldn't run, so they're not included. Refresh the results to run them.
                        </p>
                    )}
                </div>
            </div>
            {counts.length > 0 && (
                <ul className="m-0 grid list-none grid-cols-[repeat(auto-fill,minmax(9rem,1fr))] gap-3 p-0">
                    {counts.map(({ key, count, label, target }) => (
                        <li key={key} className="flex">
                            <button
                                type="button"
                                className="flex w-full cursor-pointer flex-col gap-1 rounded border bg-transparent px-4 py-3 text-left hover:bg-fill-button-tertiary-hover"
                                onClick={() => onOpen(target)}
                                data-attr={`experiment-health-overview-count-${key}`}
                            >
                                <span className="text-2xl font-semibold leading-none tabular-nums" translate="no">
                                    {count}
                                </span>
                                <span className="text-sm text-secondary">{label}</span>
                            </button>
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}
