import { useActions } from 'kea'
import { useEffect } from 'react'

import { LemonButton } from '@posthog/lemon-ui'

import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { addExperimentsToNotebookModalLogic } from '../AddExperimentsToNotebookModal/addExperimentsToNotebookModalLogic'
import { ExperimentsNotebookTable } from '../AddExperimentsToNotebookModal/ExperimentsNotebookTable'
import { QuillNotebookPickerDialog } from './QuillNotebookPickerDialog'

export type MarkdownNotebookExperimentPickerProps = {
    isOpen: boolean
    title?: string
    onClose: () => void
    onSelect: (experimentId: number) => void
}

export function MarkdownNotebookExperimentPicker({
    isOpen,
    title = 'Add experiment to notebook',
    onClose,
    onSelect,
}: MarkdownNotebookExperimentPickerProps): JSX.Element {
    const { loadExperiments, closeModal } = useActions(addExperimentsToNotebookModalLogic)
    const quillSurface = useQuillSurface()

    // The table reads from the shared experiments logic, so this picker drives its lifecycle: load on
    // open, and reset filters on close so a stale search query doesn't carry over to the next open.
    // `closeModal` resets the filters without triggering a fetch (no listener).
    useEffect(() => {
        if (isOpen) {
            loadExperiments()
        } else {
            closeModal()
        }
    }, [isOpen, loadExperiments, closeModal])

    if (quillSurface) {
        return (
            <QuillNotebookPickerDialog
                isOpen={isOpen}
                title={title}
                onClose={onClose}
                closeDataAttr="markdown-notebook-experiment-cancel"
            >
                <ExperimentsNotebookTable onSelect={onSelect} />
            </QuillNotebookPickerDialog>
        )
    }

    return (
        <LemonModal
            title={title}
            onClose={onClose}
            isOpen={isOpen}
            footer={
                <LemonButton type="secondary" data-attr="markdown-notebook-experiment-cancel" onClick={onClose}>
                    Close
                </LemonButton>
            }
        >
            <ExperimentsNotebookTable onSelect={onSelect} />
        </LemonModal>
    )
}
