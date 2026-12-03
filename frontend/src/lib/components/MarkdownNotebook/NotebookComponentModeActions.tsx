import { IconEye, IconHide, IconPencil } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import type { ComponentPanel, ComponentPanelVisibility } from './componentPanels'
import { QuillNotebookComponentModeActions } from './QuillNotebookComponentModeActions'

export type NotebookComponentModeActionsProps = {
    componentPanels: ComponentPanelVisibility
    /** False on read-only canvases, which only offer the filters toggle. */
    showResultsToggle: boolean
    filtersDisabledReason?: string
    toggleComponentPanel: (panel: ComponentPanel) => void
}

export function NotebookComponentModeActions(props: NotebookComponentModeActionsProps): JSX.Element {
    const quillSurface = useQuillSurface()
    if (quillSurface) {
        return <QuillNotebookComponentModeActions {...props} />
    }

    const { componentPanels, showResultsToggle, filtersDisabledReason, toggleComponentPanel } = props
    const filtersLabel = componentPanels.filters ? 'Hide filters' : 'Show filters'
    const resultsLabel = componentPanels.results ? 'Hide results' : 'Show results'
    return (
        <div className="MarkdownNotebook__component-mode-actions">
            <LemonButton
                aria-label={filtersLabel}
                size="xsmall"
                icon={<IconPencil />}
                active={componentPanels.filters}
                tooltip={filtersLabel}
                disabledReason={filtersDisabledReason}
                onClick={() => toggleComponentPanel('filters')}
            />
            {showResultsToggle ? (
                <LemonButton
                    aria-label={resultsLabel}
                    size="xsmall"
                    icon={componentPanels.results ? <IconEye /> : <IconHide />}
                    active={componentPanels.results}
                    tooltip={resultsLabel}
                    onClick={() => toggleComponentPanel('results')}
                />
            ) : null}
        </div>
    )
}
