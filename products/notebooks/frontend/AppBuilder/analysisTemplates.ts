import { NOTEBOOK_BLOCK_SEPARATOR } from 'lib/components/MarkdownNotebook/markdown'
import type { NotebookComponentProps } from 'lib/components/MarkdownNotebook/types'
import { RETENTION_FIRST_OCCURRENCE_MATCHING_FILTERS } from 'lib/constants'
import { uuid } from 'lib/utils/dom'
import { serializeMarkdownNotebookComponent, toNotebookPropValue } from 'scenes/notebooks/Notebook/markdownNotebookV2'

import { NodeKind, type FunnelsQuery, type RetentionQuery, type TrendsQuery } from '~/queries/schema/schema-general'
import { BaseMathType, EntityTypes, FilterLogicalOperator, RetentionPeriod } from '~/types'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { isEmptyAppLayout, newAppBlock } from './notebookAppLayout'

export const ANALYSIS_TEMPLATES = {
    activation: {
        title: 'Activation review',
        description: 'Measure the path from signup to activation and inspect recordings.',
    },
    retention: {
        title: 'Retention review',
        description: 'See whether people return after their first meaningful event.',
    },
    experiment: {
        title: 'Experiment follow-up',
        description: 'Review experiment results alongside recordings from exposed people.',
    },
    funnel: {
        title: 'Funnel investigation',
        description: 'Find conversion drop-offs and open recordings for each step.',
    },
} as const

export type AnalysisTemplateKind = keyof typeof ANALYSIS_TEMPLATES
export type AnalysisTemplateOptions =
    | { kind: 'experiment'; experimentId: number }
    | { kind: 'activation' | 'retention' | 'funnel'; entryEvent: string; outcomeEvent: string }

function validateTemplate(layout: NotebookAppLayoutApi, options: AnalysisTemplateOptions): void {
    if (layout.blocks.some((block) => block.canvas_exports !== undefined)) {
        throw new Error('Switch to a grid of cards before adding an analysis template.')
    }
    if (layout.blocks.length > 97 || (!isEmptyAppLayout(layout) && layout.tabs.length >= 20)) {
        throw new Error('Make room for a tab and three components before adding a template.')
    }
    if (
        options.kind === 'experiment'
            ? !Number.isSafeInteger(options.experimentId) || options.experimentId <= 0
            : !options.entryEvent.trim() || !options.outcomeEvent.trim()
    ) {
        throw new Error('Choose the sources for this template before saving.')
    }
}

export function buildAnalysisTemplate(
    markdown: string,
    layout: NotebookAppLayoutApi,
    options: AnalysisTemplateOptions
): {
    markdown: string
    layout: NotebookAppLayoutApi
    tabId: string
} {
    validateTemplate(layout, options)
    const empty = isEmptyAppLayout(layout)
    const tabId = empty ? layout.tabs[0].id : uuid()
    const title = ANALYSIS_TEMPLATES[options.kind].title
    const blocks = [...layout.blocks]
    const content = [markdown]
    const addCell = (tag: string, title: string, props: NotebookComponentProps): void => {
        const nodeId = uuid()
        content.push(serializeMarkdownNotebookComponent(tag, { ...props, nodeId, title }))
        blocks.push(newAppBlock('cell', tabId, { node_id: nodeId, title, display: 'output' }))
    }
    const addQuery = (title: string, source: FunnelsQuery | RetentionQuery | TrendsQuery): void =>
        addCell('Query', title, { query: toNotebookPropValue({ kind: NodeKind.InsightVizNode, source }) })
    const dateRange = { date_from: '-30d' }
    if (options.kind === 'experiment') {
        addCell('Experiment', 'Experiment results', { id: options.experimentId })
        addCell('RecordingPlaylist', 'Recordings from exposed people', {
            universalFilters: toNotebookPropValue({
                ...dateRange,
                duration: [],
                filter_group: { type: FilterLogicalOperator.And, values: [] },
                experiment_exposure: { experiment_id: options.experimentId },
            }),
        })
        blocks.push(
            newAppBlock('text', tabId, {
                text: '## Follow-up notes\n\nReview the experiment’s uncertainty and guardrails before deciding on a rollout. Use recordings to investigate behavior, then record your decision and next steps here.',
            })
        )
    } else {
        const { entryEvent, outcomeEvent } = options
        if (options.kind === 'retention') {
            addQuery('Return after the first event', {
                kind: NodeKind.RetentionQuery,
                dateRange,
                retentionFilter: {
                    targetEntity: { id: entryEvent, name: entryEvent, type: EntityTypes.EVENTS },
                    returningEntity: { id: outcomeEvent, name: outcomeEvent, type: EntityTypes.EVENTS },
                    retentionType: RETENTION_FIRST_OCCURRENCE_MATCHING_FILTERS,
                    period: RetentionPeriod.Day,
                    totalIntervals: 8,
                },
            })
        } else {
            addQuery(options.kind === 'activation' ? 'Signup to activation' : 'Conversion funnel', {
                kind: NodeKind.FunnelsQuery,
                dateRange,
                series: [entryEvent, outcomeEvent].map((event) => ({ kind: NodeKind.EventsNode, event })),
            })
        }
        addQuery(options.kind === 'retention' ? 'Returning event activity' : 'Outcome activity', {
            kind: NodeKind.TrendsQuery,
            dateRange,
            interval: 'day',
            series: [{ kind: NodeKind.EventsNode, event: outcomeEvent, math: BaseMathType.UniqueUsers }],
        })
        addCell('RecordingPlaylist', 'Recordings with the entry event', {
            universalFilters: toNotebookPropValue({
                ...dateRange,
                duration: [],
                filter_group: {
                    type: FilterLogicalOperator.And,
                    values: [
                        {
                            type: FilterLogicalOperator.And,
                            values: [{ type: EntityTypes.EVENTS, id: entryEvent, name: entryEvent }],
                        },
                    ],
                },
            }),
        })
    }
    return {
        markdown: content.filter(Boolean).join(NOTEBOOK_BLOCK_SEPARATOR),
        tabId,
        layout: {
            ...layout,
            presentation: 'grid',
            title: layout.title || title,
            tabs: empty ? [{ ...layout.tabs[0], title }] : [...layout.tabs, { id: tabId, title }],
            blocks,
        },
    }
}
