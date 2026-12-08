import type { ComponentType } from 'react'

import type { DataVisualizationNode, HogQLQuery, HogQLQueryResponse } from '~/queries/schema/schema-general'

import type { OutputTab } from './outputPaneLogic'
import type { QuillOutputToolbarProps } from './QuillOutputToolbar'

export interface OutputErrorViewProps {
    error: string | null | undefined
    /** A HogQL validation message, which reads better than the raw error when there is one. */
    validationError: string | false | null | undefined
    validationErrorCode: string | null | undefined
    cancelled: boolean
    sourceQuery: DataVisualizationNode | HogQLQuery
    showQueryScan: boolean
}

export interface OutputStateViews {
    Empty: ComponentType<{ kind: 'results' | 'chart' }>
    NoRows: ComponentType
    Error: ComponentType<OutputErrorViewProps>
    ChoosingChart: ComponentType<{ onSkip: () => void }>
}

export interface OutputFooterProps {
    response: HogQLQueryResponse | undefined
    speedTips: JSX.Element
}

/**
 * Everything about the results pane that differs between the Lemon scene and the quill workspace. The
 * host passes one surface, so the pane reads its parts rather than branching on the surface in each place.
 */
export interface OutputSurface {
    stateViews: OutputStateViews
    rootClassName: string
    chartFrameClassName: string
    Footer: ComponentType<OutputFooterProps>
    /** One toolbar over the whole pane. Without it, each section of the pane draws its own Lemon toolbar. */
    Toolbar: ComponentType<QuillOutputToolbarProps> | null
    /** Draws the results and the chart side by side. Without it, the pane draws its own Lemon split. */
    SplitOutput: ComponentType<{
        renderContent: (tab: OutputTab.Results | OutputTab.Visualization) => JSX.Element
    }> | null
}
