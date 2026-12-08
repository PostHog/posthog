import { useActions } from 'kea'
import { useMemo, useState } from 'react'

import { IconRevert } from '@posthog/icons'
import { Button, CredenzaFooter } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { QuillReplayFiltersScannerEntryPoint } from 'products/replay_vision/frontend/replay_scanners/components/QuillReplayFiltersScannerEntryPoint'
import { scannerHandoffFromFilters } from 'products/replay_vision/frontend/replay_scanners/scannerHandoffFromFilters'

import { QuillSaveFiltersModal } from '../playlist/QuillSaveFiltersModal'
import { ReplayUniversalFiltersEmbedProps } from './RecordingsUniversalFiltersEmbed'
import { sessionRecordingSavedFiltersLogic } from './sessionRecordingSavedFiltersLogic'

export function QuillReplayFiltersFooter({
    filters,
    resetFilters,
    totalFiltersCount,
}: Pick<ReplayUniversalFiltersEmbedProps, 'filters' | 'resetFilters' | 'totalFiltersCount'>): JSX.Element {
    const [saveModalOpen, setSaveModalOpen] = useState(false)
    const showFeedbackButton = useFeatureFlag('SHOW_REPLAY_FILTERS_FEEDBACK_BUTTON')
    // A scanner keeps less of the filter set than this panel does, so what it would actually watch
    // decides both the destination and whether the button is worth offering.
    const scannerHandoff = useMemo(() => scannerHandoffFromFilters(filters), [filters])
    const { setAppliedSavedFilter } = useActions(sessionRecordingSavedFiltersLogic)

    return (
        <CredenzaFooter>
            {showFeedbackButton && (
                <Button
                    id="replay-filters-feedback-button"
                    variant="link-muted"
                    className="sm:mr-auto"
                    data-attr="replay-filters-feedback-button"
                >
                    Unexpected filter results?
                </Button>
            )}
            <QuillReplayFiltersScannerEntryPoint handoff={scannerHandoff} />
            <Button
                variant="outline"
                onClick={() => {
                    resetFilters?.()
                    setAppliedSavedFilter(null)
                }}
                disabledReason={!(resetFilters && (totalFiltersCount ?? 0) > 0) ? 'No filters applied' : undefined}
                data-attr="filters-reset-all"
            >
                <IconRevert />
                Reset filters
            </Button>
            <Button variant="primary" onClick={() => setSaveModalOpen(true)} data-attr="filters-save-modal-open">
                Save as new filter
            </Button>
            <QuillSaveFiltersModal isOpen={saveModalOpen} setIsOpen={setSaveModalOpen} filters={filters} />
        </CredenzaFooter>
    )
}
