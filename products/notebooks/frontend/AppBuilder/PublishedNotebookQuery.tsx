import { Suspense } from 'react'

import { LemonBanner, Spinner } from '@posthog/lemon-ui'

import type { NotebookComponentBlockNode, NotebookComponentProps } from 'lib/components/MarkdownNotebook/types'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { getSqlV2PropsFromQueryProp } from 'scenes/notebooks/Notebook/markdownNotebookV2'

import { getBreakdownValueKey } from '~/queries/nodes/DataVisualization/Components/seriesBreakdownLogic'
import { applyVisualizationType, columnsFromResponse } from '~/queries/nodes/DataVisualization/dataVisualizationLogic'
import { Query } from '~/queries/Query/Query'
import { DataVisualizationNode, HogQLQueryResponse, NodeKind } from '~/queries/schema/schema-general'
import type { QueryContext } from '~/queries/types'
import { ChartDisplayType } from '~/types'

import type { NotebookAppBlockApi } from '../generated/api.schemas'
import { type PublishedRunResult, type SavedRows, savedQueryResult } from './notebookAppPublishedResults'
import type { ViewerOutput } from './notebookAppViewerLogic'

const NotebookAppSubmission = lazyWithRetry(() =>
    import('./NotebookAppSubmission').then(({ NotebookAppSubmission }) => ({ default: NotebookAppSubmission }))
)

function publishedVisualization(
    attributes: NotebookComponentProps,
    result: HogQLQueryResponse,
    sql?: string
): DataVisualizationNode {
    const viz: DataVisualizationNode = {
        kind: NodeKind.DataVisualizationNode,
        display: ChartDisplayType.Auto,
        ...(attributes.vizQuery as Partial<DataVisualizationNode>),
        source: {
            kind: NodeKind.HogQLQuery,
            query: sql || String(attributes.code || ''),
            connectionId: typeof attributes.connectionId === 'string' ? attributes.connectionId : undefined,
            sendRawQuery: attributes.sendRawQuery === true || undefined,
        },
    }
    if (attributes.outputTab === 'results') {
        viz.display = ChartDisplayType.ActionsTable
    }
    viz.chartSettings = applyVisualizationType(
        viz,
        viz.display ?? ChartDisplayType.Auto,
        columnsFromResponse(result),
        result.results.length
    ).chartSettings
    return viz
}

export function rowForChartSelection(
    result: Pick<HogQLQueryResponse, 'columns' | 'results'>,
    column: string,
    value: unknown,
    index: number,
    breakdownColumn?: string | null,
    breakdown?: string
): Record<string, unknown> | null {
    const columns = result.columns ?? []
    let row = result.results[index]
    if (breakdown !== undefined) {
        const x = columns.indexOf(column)
        const group = columns.indexOf(breakdownColumn ?? '')
        const matches = result.results.filter(
            (candidate) => candidate[x] === value && getBreakdownValueKey(candidate[group]) === breakdown
        )
        if (matches.length !== 1) {
            return null
        }
        row = matches[0]
    }
    return row ? Object.fromEntries(columns.map((name, i) => [name, row[i]])) : null
}

function rowSummary(rows: SavedRows, count: number, draft: boolean): string {
    switch (rows) {
        case 'partial':
            return `Only the first ${count} saved rows are available.`
        case 'capped':
            return `Showing ${count} saved rows, the limit for a SQL run.`
        case 'complete':
            return draft ? 'Saved notebook result' : 'Published result'
    }
}

function publishedQueryHeight(
    display: ChartDisplayType | undefined,
    height: NotebookComponentProps[string]
): number | undefined {
    if (display === ChartDisplayType.BoldNumber || display === ChartDisplayType.Metric) {
        return undefined
    }
    return Math.max(160, Math.min(Number(height) || 320, 1000))
}

export function PublishedNotebookQuery({
    cell,
    block,
    submissionSession,
    project,
    pendingInputs,
    current,
    pinned,
    sessionId,
    chartInputFilters,
    draft = false,
    selectionColumn,
    onSelectResultRow,
}: {
    cell: NotebookComponentBlockNode
    block: NotebookAppBlockApi
    submissionSession: string
    project: string
    pendingInputs: boolean
    current?: ViewerOutput
    pinned?: PublishedRunResult
    sessionId: string
    draft?: boolean
    onSelectResultRow?: QueryContext['onSelectResultRow']
    selectionColumn?: string
    chartInputFilters: QueryContext['chartInputFilters']
}): JSX.Element {
    const attributes = { ...cell.props, ...getSqlV2PropsFromQueryProp(cell.props) }
    const output = current
        ? { result: current.result, rows: 'complete' as const }
        : savedQueryResult(attributes, pinned)
    if (output === 'loading') {
        return <Spinner />
    }
    if (output === 'unavailable') {
        return <LemonBanner type="info">The saved result is unavailable.</LemonBanner>
    }
    if (!output) {
        return (
            <LemonBanner type="info">
                {draft ? 'No saved notebook result for this cell.' : 'No published result for this cell.'}
            </LemonBanner>
        )
    }
    const { result, rows } = output
    const key = sessionId + '-' + cell.id + '-' + (current?.generation ?? 'published')
    if (!draft && block.submit_action) {
        return (
            <>
                <Suspense fallback={<Spinner />}>
                    <NotebookAppSubmission
                        key={key}
                        sessionId={submissionSession}
                        draftKey={JSON.stringify([block.id, cell.id, current?.generation ?? 'published'])}
                        action={block.submit_action}
                        workflowId={block.workflow_id}
                        project={project}
                        columns={(result.columns ?? []).map(String)}
                        rows={result.results}
                        pendingInputs={pendingInputs}
                    />
                </Suspense>
                {!current && <small className="text-secondary">{rowSummary(rows, result.results.length, draft)}</small>}
            </>
        )
    }
    const viz = publishedVisualization(
        rows === 'partial' ? { ...attributes, outputTab: 'results' } : attributes,
        result,
        current?.query
    )
    const height = publishedQueryHeight(viz.display, attributes.height)
    const filters: QueryContext['chartInputFilters'] =
        selectionColumn && onSelectResultRow
            ? {
                  [selectionColumn]: (value, index, breakdown) => {
                      const row = rowForChartSelection(
                          result,
                          selectionColumn,
                          value,
                          index,
                          viz.chartSettings?.seriesBreakdownColumn,
                          breakdown
                      )
                      if (row) {
                          onSelectResultRow(row)
                      } else {
                          lemonToast.info('This chart point does not identify a single result row.')
                      }
                  },
              }
            : chartInputFilters
    return (
        <div className="NotebookAppBuilder__published-query min-w-0">
            <div className="flex min-h-0 flex-col overflow-auto" style={{ height }}>
                <Query
                    key={key}
                    uniqueKey={'SQLEditor-notebook-app-' + key}
                    query={viz}
                    cachedResults={result}
                    context={{ chartInputFilters: filters, onSelectResultRow }}
                    readOnly
                    embedded
                />
            </div>
            {!current && <small className="text-secondary">{rowSummary(rows, result.results.length, draft)}</small>}
        </div>
    )
}
