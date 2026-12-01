import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { Link } from '@posthog/lemon-ui'
import { Button, ButtonGroup, SelectTriggerIcon } from '@posthog/quill'

import { getRuntimeFromLib } from 'lib/components/Errors/utils'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { cn } from 'lib/utils/css-classes'
import { Params } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { ErrorTrackingIssue } from '~/queries/schema/schema-general'

import { sourceDisplay } from '../utils'
import { AssigneeIconDisplay, AssigneeLabelDisplay } from './Assignee/AssigneeDisplay'
import { QuillAssigneeSelect } from './Assignee/QuillAssigneeSelect'
import { issueActionsLogic } from './IssueActions/issueActionsLogic'
import { issueFiltersLogic, updateFilterSearchParams } from './IssueFilters/issueFiltersLogic'
import { issueQueryOptionsLogic } from './IssueQueryOptions/issueQueryOptionsLogic'
import { IssueSeveritySelect } from './IssueSeveritySelect'
import { IssueStatusSelect } from './IssueStatusSelect'
import { IssueTagsButton } from './IssueTagsButton/IssueTagsButton'
import { RuntimeIcon } from './RuntimeIcon'

export function IssueListIssue({
    record,
    quill = false,
}: {
    record: ErrorTrackingIssue
    quill?: boolean
}): JSX.Element {
    const { updateIssueAssignee, updateIssueSeverity, updateIssueStatus } = useActions(issueActionsLogic)
    const { severityUpdateInFlightIds } = useValues(issueActionsLogic)
    const { dateRange, filterGroup, filterTestAccounts, searchQuery } = useValues(issueFiltersLogic)
    const { setIssueTagState } = useActions(issueQueryOptionsLogic)
    const hasIssueTags = useFeatureFlag('ERROR_TRACKING_ISSUE_TAGS')
    const runtime = getRuntimeFromLib(record.library)

    // Keep params in sync between listing and details views
    const issueUrl = useMemo(() => {
        const params: Params = {}
        updateFilterSearchParams(params, {
            dateRange,
            filterGroup,
            filterTestAccounts,
            searchQuery,
        })
        return urls.errorTrackingIssue(record.id, {
            timestamp: record.last_seen,
            ...params,
        })
    }, [dateRange, filterGroup, filterTestAccounts, searchQuery, record.last_seen, record.id])

    const runtimeIcon = <RuntimeIcon className="shrink-0" runtime={runtime} fontSize="0.7rem" />
    const title = (
        <span
            className={cn('min-w-0 font-semibold', quill ? 'truncate' : 'line-clamp-1')}
            title={quill ? (record.name ?? undefined) : undefined}
        >
            {record.name || 'Unknown Type'}
        </span>
    )
    const controls = (
        <>
            <IssueStatusSelect status={record.status} onChange={(status) => updateIssueStatus(record.id, status)} />
            <IssueSeveritySelect
                severity={record.severity}
                onChange={(severity) => updateIssueSeverity(record.id, severity)}
                loading={severityUpdateInFlightIds.includes(record.id)}
            />
            <QuillAssigneeSelect
                assignee={record.assignee}
                onChange={(assignee) => updateIssueAssignee(record.id, assignee)}
            >
                {(anyAssignee) => (
                    <Button variant="outline" size="sm">
                        <AssigneeIconDisplay assignee={anyAssignee} size="xsmall" />
                        <AssigneeLabelDisplay
                            assignee={anyAssignee}
                            className={cn('text-xs text-secondary', quill && 'max-w-24 truncate')}
                            size="xsmall"
                        />
                        <SelectTriggerIcon />
                    </Button>
                )}
            </QuillAssigneeSelect>
            {hasIssueTags && (
                <IssueTagsButton
                    tags={record.tags}
                    onTagClick={(key) => setIssueTagState(key, 'has')}
                    surface="issues_list"
                />
            )}
        </>
    )

    return (
        <div className="flex min-w-0 flex-col gap-[2px]">
            {quill ? (
                <Button
                    variant="link-foreground"
                    size="sm"
                    className="max-w-full justify-start self-start"
                    render={<LinkPrimitive to={issueUrl} />}
                >
                    {runtimeIcon}
                    {title}
                </Button>
            ) : (
                <Link className="flex-1 pr-12 text-[0.9rem]" to={issueUrl}>
                    <div className="flex items-center gap-2 h-(--line-height)">
                        {runtimeIcon}
                        {title}
                    </div>
                </Link>
            )}
            <div
                title={record.description || undefined}
                className={cn(
                    'font-medium line-clamp-1',
                    quill ? 'text-muted-foreground' : 'text-[var(--gray-8)] h-(--line-height)'
                )}
            >
                {record.description}
            </div>
            {(record.function || record.source) && (
                <div
                    className={cn(
                        'line-clamp-1 italic font-light',
                        quill ? 'text-muted-foreground' : 'text-[var(--gray-6)] h-(--line-height)'
                    )}
                >
                    {record.function}
                    {record.source ? <> in {sourceDisplay(record.source)}</> : <></>}
                </div>
            )}
            {quill ? (
                <div className="mt-1 flex flex-wrap items-center gap-1">{controls}</div>
            ) : (
                <div className="my-1 flex h-6 items-center text-secondary">
                    <ButtonGroup>{controls}</ButtonGroup>
                </div>
            )}
        </div>
    )
}
