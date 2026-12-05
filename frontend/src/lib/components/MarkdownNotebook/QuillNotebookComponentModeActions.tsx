import { IconEye, IconHide, IconPencil } from '@posthog/icons'
import { Toolbar, ToolbarButton } from '@posthog/quill'

import type { NotebookComponentModeActionsProps } from './NotebookComponentModeActions'

export function QuillNotebookComponentModeActions({
    componentPanels,
    showResultsToggle,
    filtersDisabledReason,
    toggleComponentPanel,
}: NotebookComponentModeActionsProps): JSX.Element {
    const filtersLabel = componentPanels.filters ? 'Hide filters' : 'Show filters'
    const resultsLabel = componentPanels.results ? 'Hide results' : 'Show results'
    return (
        <Toolbar aria-label="Block panels" className="flex-nowrap">
            <ToolbarButton
                size="icon"
                aria-label={filtersLabel}
                tooltip={filtersLabel}
                pressed={componentPanels.filters}
                disabledReason={filtersDisabledReason}
                onClick={() => toggleComponentPanel('filters')}
            >
                <IconPencil />
            </ToolbarButton>
            {showResultsToggle ? (
                <ToolbarButton
                    size="icon"
                    aria-label={resultsLabel}
                    tooltip={resultsLabel}
                    pressed={componentPanels.results}
                    onClick={() => toggleComponentPanel('results')}
                >
                    {componentPanels.results ? <IconEye /> : <IconHide />}
                </ToolbarButton>
            ) : null}
        </Toolbar>
    )
}
