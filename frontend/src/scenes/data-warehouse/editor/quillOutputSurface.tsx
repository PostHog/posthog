import { useValues } from 'kea'

import {
    Button,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Spinner,
} from '@posthog/quill'

import { getInsightValidationDetail } from 'scenes/insights/EmptyStates'

import type { OutputStateViews, OutputSurface } from './outputSurface'
import { QuillOutputEmptyState } from './QuillOutputEmptyState'
import { QuillOutputErrorState } from './QuillOutputErrorState'
import { QuillOutputFooter } from './QuillOutputFooter'
import { QuillOutputToolbar } from './QuillOutputToolbar'
import { QuillSplitOutput } from './QuillSplitOutput'
import { sqlEditorLogic } from './sqlEditorLogic'

const QUILL_OUTPUT_STATE_VIEWS: OutputStateViews = {
    Empty: function QuillEmpty({ kind }) {
        const { singleStatement } = useValues(sqlEditorLogic)
        return <QuillOutputEmptyState kind={kind} singleStatement={!!singleStatement} />
    },
    NoRows: function QuillNoRows() {
        return (
            <Empty
                className="min-h-0 flex-1 justify-center-safe! overflow-y-auto"
                data-attr="sql-editor-output-pane-no-rows-state"
            >
                <EmptyHeader>
                    <EmptyTitle>No rows</EmptyTitle>
                    <EmptyDescription>The query ran and returned no rows.</EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    },
    Error: function QuillError({ error, validationError, cancelled, showQueryScan }) {
        return (
            <QuillOutputErrorState
                error={validationError ? getInsightValidationDetail(validationError) : error}
                cancelled={cancelled}
                showQueryScan={showQueryScan}
            />
        )
    },
    ChoosingChart: function QuillChoosingChart({ onSkip }) {
        return (
            <Empty
                className="min-h-0 flex-1 justify-center-safe! overflow-y-auto"
                data-attr="sql-editor-chart-loading"
                aria-busy="true"
            >
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <Spinner />
                    </EmptyMedia>
                    <EmptyTitle role="status">Choosing a chart…</EmptyTitle>
                </EmptyHeader>
                <EmptyContent>
                    <Button variant="outline" onClick={onSkip}>
                        Show results now
                    </Button>
                </EmptyContent>
            </Empty>
        )
    },
}

export const QUILL_OUTPUT_SURFACE: OutputSurface = {
    stateViews: QUILL_OUTPUT_STATE_VIEWS,
    rootClassName: 'OutputPane--quill bg-background',
    chartFrameClassName: '',
    Footer: QuillOutputFooter,
    Toolbar: QuillOutputToolbar,
    SplitOutput: QuillSplitOutput,
}
