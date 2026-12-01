import { BindLogic, useValues } from 'kea'
import { useRef } from 'react'

import { Tooltip } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { humanFriendlyLargeNumber } from 'lib/utils/numbers'

import { SceneStickyBar, useSceneStickyBarBottom } from '~/layout/scenes/components/SceneStickyBar'
import { insightVizDataNodeKey } from '~/queries/nodes/InsightViz/insightVizKeys'
import { Query } from '~/queries/Query/Query'
import { ErrorTrackingIssue } from '~/queries/schema/schema-general'
import {
    QueryContext,
    QueryContextColumn,
    QueryContextColumnComponent,
    QueryContextColumnTitleComponent,
} from '~/queries/types'
import { InsightLogicProps } from '~/types'

import { IssueActions } from 'products/error_tracking/frontend/components/IssueActions/IssueActions'
import { SuppressSimilarIssuesDialog } from 'products/error_tracking/frontend/components/SuppressSimilarIssues/SuppressSimilarIssuesDialog'
import { IssueListTitleColumn, IssueListTitleHeader } from 'products/error_tracking/frontend/components/TableColumns'
import { bulkSelectLogic } from 'products/error_tracking/frontend/logics/bulkSelectLogic'
import { issuesDataNodeLogic } from 'products/error_tracking/frontend/logics/issuesDataNodeLogic'
import { errorTrackingSceneLogic } from 'products/error_tracking/frontend/scenes/ErrorTrackingScene/errorTrackingSceneLogic'

import { IssueListVolume } from './IssueListVolume'
import { IssuesFilters } from './IssuesFilters'
import { QuillIssuesTable } from './QuillIssuesTable'

const VolumeColumn: QueryContextColumnComponent = ({ record }) => (
    <IssueListVolume record={record as ErrorTrackingIssue} />
)

const VolumeColumnHeader: QueryContextColumnTitleComponent = ({ columnName }) => {
    return (
        <div className="flex w-full min-w-0 justify-center items-center">
            <div>{columnName}</div>
        </div>
    )
}

const TitleHeader: QueryContextColumnTitleComponent = (): JSX.Element => {
    const { results } = useValues(issuesDataNodeLogic)

    return <IssueListTitleHeader results={results} />
}

const TitleColumn: QueryContextColumnComponent = (props): JSX.Element => {
    const { results } = useValues(issuesDataNodeLogic)

    return <IssueListTitleColumn results={results} {...props} />
}

const CountColumn = ({ record, columnName }: { record: unknown; columnName: string }): JSX.Element => {
    const aggregations = (record as ErrorTrackingIssue).aggregations
    const count = aggregations ? aggregations[columnName as 'occurrences' | 'sessions' | 'users'] : 0

    return (
        <span className="text-lg font-medium">
            {columnName === 'sessions' && count === 0 ? (
                <Tooltip title="No $session_id was set for any event in this issue" delayMs={0}>
                    -
                </Tooltip>
            ) : (
                humanFriendlyLargeNumber(count)
            )}
        </span>
    )
}

const ISSUE_COUNT_COLUMN_WIDTH = 'clamp(4.75rem, 5vw, 5.5rem)'

const defaultColumns: Record<string, QueryContextColumn> = {
    error: {
        width: '50%',
        render: TitleColumn,
        renderTitle: TitleHeader,
    },
    occurrences: { align: 'center', width: ISSUE_COUNT_COLUMN_WIDTH, render: CountColumn },
    sessions: { align: 'center', width: ISSUE_COUNT_COLUMN_WIDTH, render: CountColumn },
    users: { align: 'center', width: ISSUE_COUNT_COLUMN_WIDTH, render: CountColumn },
    volume: {
        align: 'center',
        width: 'clamp(12rem, 20vw, 13rem)',
        renderTitle: VolumeColumnHeader,
        render: VolumeColumn,
    },
}

export const useIssueQueryContext = (): QueryContext => {
    return {
        columns: defaultColumns,
        showOpenEditorButton: false,
        insightProps: insightProps,
        ...EMPTY_STATE,
    }
}

const EMPTY_STATE = {
    emptyStateHeading: 'No issues found',
    emptyStateDetail: 'Try changing the date range, changing the filters or removing the assignee.',
}

const insightProps: InsightLogicProps = {
    dashboardItemId: 'new-ErrorTrackingQuery',
}

export function IssuesList(): JSX.Element {
    const { query } = useValues(errorTrackingSceneLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const dataNodeKey = insightVizDataNodeKey(insightProps)
    // Keep the column headers visible below the filter bar while the list scrolls
    const context: QueryContext = { ...useIssueQueryContext(), dataTableStickyHeader: true }
    const stickyBarRef = useRef<HTMLDivElement>(null)
    const stickyBarBottom = useSceneStickyBarBottom(stickyBarRef)

    return (
        <BindLogic logic={issuesDataNodeLogic} props={{ key: dataNodeKey, query: query.source }}>
            {/* first:-mt-4 tucks the bar flush under the tab bar, but only when no banner
                renders above — an unconditional -mt-4 would cover the banner's bottom edge */}
            <SceneStickyBar ref={stickyBarRef} className="first:-mt-4" showBorderBottom={false}>
                <IssuesFilters />
                <ListOptions />
            </SceneStickyBar>

            <div
                data-attr="error-tracking-issue-row"
                // eslint-disable-next-line react/forbid-dom-props
                style={
                    {
                        [todayRailNav ? '--quill-table-sticky-top' : '--lemon-table-sticky-header-top']:
                            `${stickyBarBottom}px`,
                    } as React.CSSProperties
                }
            >
                {todayRailNav ? (
                    <QuillIssuesTable dataNodeKey={dataNodeKey} query={query.source} {...EMPTY_STATE} />
                ) : (
                    <Query query={query} context={context} />
                )}
            </div>
            <SuppressSimilarIssuesDialog />
        </BindLogic>
    )
}

export const ListOptions = (): JSX.Element | null => {
    const { selectedIssueIds } = useValues(bulkSelectLogic)
    const { results } = useValues(issuesDataNodeLogic)

    if (selectedIssueIds.length > 0) {
        return <IssueActions issues={results} selectedIds={selectedIssueIds} />
    }

    return null
}
