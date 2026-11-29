import { useActions, useValues } from 'kea'

import { LemonButton, LemonSkeleton, LemonTable, LemonTag, Link } from '@posthog/lemon-ui'
import type { LemonTagType } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { pluralize } from 'lib/utils/strings'

import type { DataHealthIssueApi } from 'products/data_warehouse/frontend/generated/api.schemas'

import {
    canStopTracking,
    isStoppable,
    pipelineOverviewSceneLogic,
    stopTrackingDisabledReason,
} from './pipelineOverviewSceneLogic'

const STATUS_LABELS: Record<string, string> = {
    failed: 'Failed',
    billing_limit: 'Billing limit',
    degraded: 'Degraded',
    disabled: 'Disabled',
}

const STATUS_TAG_TYPES: Record<string, LemonTagType> = {
    failed: 'danger',
    billing_limit: 'warning',
    degraded: 'warning',
    disabled: 'muted',
}

const TYPE_LABELS: Record<string, string> = {
    external_data_sync: 'Sync',
    source: 'Source',
}

export function PipelineHealth(): JSX.Element {
    const {
        issuesBySeverity,
        healthIssues,
        healthIssuesLoading,
        hasStoppableIssues,
        stoppableIssuesKey,
        stoppingTrackingIds,
    } = useValues(pipelineOverviewSceneLogic)
    const { stopTracking } = useActions(pipelineOverviewSceneLogic)

    if (healthIssuesLoading && healthIssues === null) {
        return <LemonSkeleton className="h-32 w-full" />
    }

    if (healthIssues !== null && issuesBySeverity.length === 0) {
        return (
            <div className="rounded border border-primary bg-surface-primary px-4 py-6 text-center text-muted">
                Every pipeline is healthy.
            </div>
        )
    }

    return (
        <LemonTable<DataHealthIssueApi>
            id="etl-health"
            dataSource={issuesBySeverity}
            rowKey="id"
            size="small"
            loading={healthIssuesLoading && healthIssues !== null}
            nouns={['issue', 'issues']}
            bulkSelection={
                hasStoppableIssues
                    ? {
                          getKey: (issue) => issue.id,
                          isRowSelectable: (issue) => {
                              if (!canStopTracking(issue)) {
                                  return { disabledReason: 'Only tables marked Disabled can stop being tracked here' }
                              }
                              const disabledReason = stopTrackingDisabledReason(issue)
                              return disabledReason ? { disabledReason } : true
                          },
                          clearSelectionKey: stoppableIssuesKey,
                          rowAriaLabel: (issue) => `Select ${issue.name}`,
                          noun: ['table', 'tables'],
                          barClassName: 'mb-2',
                          renderActions: (ctx) => {
                              const selected = ctx.selectedRecords.filter(isStoppable)
                              return (
                                  <LemonButton
                                      type="secondary"
                                      size="small"
                                      data-attr="etl-health-bulk-stop-tracking"
                                      loading={selected.some((issue) => stoppingTrackingIds.includes(issue.id))}
                                      disabledReason={
                                          selected.length === 0 ? 'Select a table marked Disabled' : undefined
                                      }
                                      tooltip={`Keep ${pluralize(selected.length, 'this table', 'these tables', false)} off and stop reporting ${pluralize(selected.length, 'it', 'them', false)} here. No sync starts.`}
                                      onClick={() => {
                                          stopTracking(selected, 'bulk_selection')
                                          ctx.clearSelection()
                                      }}
                                  >
                                      Stop tracking
                                  </LemonButton>
                              )
                          },
                      }
                    : undefined
            }
            columns={[
                {
                    title: 'What',
                    key: 'name',
                    render: (_, issue) => (
                        <div className="flex min-w-0 flex-col">
                            {issue.url ? (
                                <Link to={issue.url} className="truncate font-medium">
                                    {issue.name}
                                </Link>
                            ) : (
                                <span className="truncate font-medium">{issue.name}</span>
                            )}
                            <span className="text-xs text-muted">
                                {TYPE_LABELS[issue.type] ?? issue.type}
                                {issue.source_type ? ` · ${issue.source_type}` : ''}
                            </span>
                        </div>
                    ),
                },
                {
                    title: 'Status',
                    key: 'status',
                    width: 140,
                    render: (_, issue) => (
                        <LemonTag type={STATUS_TAG_TYPES[issue.status] ?? 'default'}>
                            {STATUS_LABELS[issue.status] ?? issue.status}
                        </LemonTag>
                    ),
                },
                {
                    title: 'Error',
                    key: 'error',
                    render: (_, issue) =>
                        issue.error ? (
                            <span className="line-clamp-2 font-mono text-xs text-secondary">{issue.error}</span>
                        ) : (
                            <span className="text-muted">—</span>
                        ),
                },
                {
                    // The endpoint sends the last *successful* sync here, not the moment the
                    // failure started, so "Never" is the honest reading of a null.
                    title: 'Last synced',
                    key: 'failed_at',
                    width: 140,
                    render: (_, issue) =>
                        issue.failed_at ? (
                            <TZLabel time={issue.failed_at} />
                        ) : (
                            <span className="text-muted">Never</span>
                        ),
                },
                {
                    title: '',
                    key: 'actions',
                    width: 120,
                    render: (_, issue) => (
                        <div className="flex flex-wrap justify-end gap-1">
                            {canStopTracking(issue) ? (
                                <LemonButton
                                    type="tertiary"
                                    size="xsmall"
                                    data-attr="etl-health-stop-tracking"
                                    loading={stoppingTrackingIds.includes(issue.id)}
                                    disabledReason={stopTrackingDisabledReason(issue)}
                                    tooltip="Keep this table off and stop reporting it here. No sync starts."
                                    onClick={() => stopTracking([issue], 'row')}
                                >
                                    Stop tracking
                                </LemonButton>
                            ) : null}
                            {issue.url ? (
                                <LemonButton type="tertiary" size="xsmall" to={issue.url} data-attr="etl-health-view">
                                    View
                                </LemonButton>
                            ) : null}
                        </div>
                    ),
                },
            ]}
        />
    )
}
