import { useActions, useValues } from 'kea'

import { IconCopy } from '@posthog/icons'
import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { MarkdownTextDiff } from 'lib/components/MarkdownNotebook'
import type { NotebookCollaborationConflict } from 'lib/components/MarkdownNotebook'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { notebookLogic } from './notebookLogic'
import {
    MERGE_CONFLICTS_DESCRIPTION,
    MERGE_CONFLICTS_TITLE,
    copyCollaboratorVersion,
    getMergeConflictMessage,
    isRemoteDeletion,
} from './notebookMergeConflicts'
import { QuillNotebookMergeConflictDetails } from './QuillNotebookMergeConflictDetails'

function ConflictItem({ conflict }: { conflict: NotebookCollaborationConflict }): JSX.Element {
    return (
        <div className="border rounded overflow-hidden">
            <div className="flex items-center justify-between gap-2 p-2 border-b bg-surface-secondary">
                <span className="text-xs font-medium text-secondary">{getMergeConflictMessage(conflict)}</span>
                {!isRemoteDeletion(conflict) && (
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        icon={<IconCopy />}
                        onClick={() => copyCollaboratorVersion(conflict)}
                    >
                        Copy their version
                    </LemonButton>
                )}
            </div>
            <div className="p-3 max-h-60 overflow-y-auto overflow-x-hidden break-words font-mono text-sm">
                <MarkdownTextDiff before={conflict.remoteMarkdown} after={conflict.localMarkdown} />
            </div>
        </div>
    )
}

export function NotebookMergeConflictDetails(): JSX.Element {
    const { markdownMergeConflictDetails } = useValues(notebookLogic)
    const { dismissMarkdownMergeConflictDetails } = useActions(notebookLogic)
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return <QuillNotebookMergeConflictDetails />
    }

    return (
        <LemonModal
            isOpen={!!markdownMergeConflictDetails}
            onClose={dismissMarkdownMergeConflictDetails}
            title={MERGE_CONFLICTS_TITLE}
            description={MERGE_CONFLICTS_DESCRIPTION}
            footer={
                <LemonButton type="primary" onClick={dismissMarkdownMergeConflictDetails}>
                    Close
                </LemonButton>
            }
            width={720}
        >
            <div className="flex flex-col gap-3">
                <div className="flex gap-4 text-xs text-secondary">
                    <span>
                        <del className="text-danger bg-danger-highlight line-through">A collaborator wrote</del>
                    </span>
                    <span>
                        <ins className="text-success bg-success-highlight no-underline">Your version (kept)</ins>
                    </span>
                </div>
                {(markdownMergeConflictDetails ?? []).map((conflict, index) => (
                    <ConflictItem key={`${conflict.nodeId}-${index}`} conflict={conflict} />
                ))}
            </div>
        </LemonModal>
    )
}
