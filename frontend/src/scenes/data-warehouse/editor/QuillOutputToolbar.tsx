import { IconColumns, IconGear, IconGraph } from '@posthog/icons'
import { Button, ButtonGroup, Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import { IconTableChart } from 'lib/lemon-ui/icons'

import type { HogQLQueryResponse } from '~/queries/schema/schema-general'
import type { ExportContext } from '~/types'

import { OutputTab } from './outputPaneLogic'
import { QuillChartTypeMenu } from './QuillChartTypeMenu'
import { QuillResultsExportMenu } from './QuillResultsExportMenu'

export interface QuillOutputToolbarProps {
    activeTab: OutputTab
    onActiveTabChange: (tab: OutputTab) => void
    response: HogQLQueryResponse | undefined
    rows: Record<string, any>[]
    hasColumns: boolean
    exportContext: ExportContext | undefined
    settingsOpen: boolean
    onToggleChartSettingsPanel: () => void
}

/**
 * The results pane's tab strip and actions in the quill editor. "Both" shows the results and the
 * chart side by side, so both sets of actions show.
 */
export function QuillOutputToolbar({
    activeTab,
    onActiveTabChange,
    response,
    rows,
    hasColumns,
    exportContext,
    settingsOpen,
    onToggleChartSettingsPanel,
}: QuillOutputToolbarProps): JSX.Element {
    const showResultsActions = activeTab !== OutputTab.Visualization
    const showChartActions = activeTab !== OutputTab.Results
    const noResultsReason = !hasColumns ? 'No results to visualize' : undefined

    return (
        <div className="flex min-h-10 shrink-0 flex-wrap items-center gap-x-2 gap-y-1 border-b px-2">
            <Tabs value={activeTab} onValueChange={(value) => onActiveTabChange(value as OutputTab)}>
                <TabsList variant="line" className="h-10">
                    <TabsTrigger value={OutputTab.Results}>
                        <IconTableChart />
                        Results
                    </TabsTrigger>
                    <TabsTrigger value={OutputTab.Visualization}>
                        <IconGraph />
                        Chart
                    </TabsTrigger>
                    {/* Same data-attr as the legacy editor's split toggle, so both count as one action. */}
                    <TabsTrigger value={OutputTab.Both} data-attr="sql-editor-output-split-toggle">
                        <IconColumns />
                        Both
                    </TabsTrigger>
                </TabsList>
            </Tabs>
            <div className="ms-auto">
                <ButtonGroup>
                    {showChartActions ? (
                        <>
                            <QuillChartTypeMenu disabledReason={noResultsReason} />
                            <Button
                                variant="outline"
                                size="icon"
                                aria-pressed={settingsOpen}
                                onClick={() => onToggleChartSettingsPanel()}
                                disabledReason={noResultsReason}
                                aria-label="Chart settings"
                                tooltip="Chart settings"
                                data-attr="sql-editor-visualization-settings-button"
                            >
                                <IconGear />
                            </Button>
                        </>
                    ) : null}
                    {showResultsActions ? (
                        <QuillResultsExportMenu response={response} rows={rows} exportContext={exportContext} />
                    ) : null}
                </ButtonGroup>
            </div>
        </div>
    )
}
