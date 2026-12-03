import { LemonButton } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { useSummarizeInsight } from 'scenes/insights/summarizeInsight'
import { SavedInsightsTable } from 'scenes/saved-insights/SavedInsightsTable'

import { QuillNotebookPickerDialog } from './QuillNotebookPickerDialog'

export type MarkdownNotebookSavedInsightPickerProps = {
    isOpen: boolean
    title?: string
    onClose: () => void
    onSelect: (shortId: string, title: string) => void
}

export function MarkdownNotebookSavedInsightPicker({
    isOpen,
    title = 'Add insight to notebook',
    onClose,
    onSelect,
}: MarkdownNotebookSavedInsightPickerProps): JSX.Element {
    const summarizeInsight = useSummarizeInsight()
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const table = (
        <SavedInsightsTable
            onToggle={(insight) => onSelect(insight.short_id, insight.name || summarizeInsight(insight.query))}
        />
    )

    if (todayRailNav) {
        return (
            <QuillNotebookPickerDialog
                isOpen={isOpen}
                title={title}
                onClose={onClose}
                closeDataAttr="markdown-notebook-saved-insight-cancel"
            >
                {table}
            </QuillNotebookPickerDialog>
        )
    }

    return (
        <LemonModal
            title={title}
            onClose={onClose}
            isOpen={isOpen}
            footer={
                <LemonButton type="secondary" data-attr="markdown-notebook-saved-insight-cancel" onClick={onClose}>
                    Close
                </LemonButton>
            }
        >
            {table}
        </LemonModal>
    )
}
