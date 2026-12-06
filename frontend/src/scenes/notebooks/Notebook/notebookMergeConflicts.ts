import type { NotebookCollaborationConflict } from 'lib/components/MarkdownNotebook'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

export const MERGE_CONFLICTS_TITLE = 'Review merge conflicts'
export const MERGE_CONFLICTS_DESCRIPTION =
    "These edits couldn't be merged automatically, so your version is showing. The collaborator's conflicting text is below in case you want to recover it."

export function isRemoteDeletion(conflict: NotebookCollaborationConflict): boolean {
    return !conflict.remoteMarkdown
}

export function getMergeConflictMessage(conflict: NotebookCollaborationConflict): string {
    if (isRemoteDeletion(conflict)) {
        return 'A collaborator deleted this block — your edit was kept'
    }
    if (!conflict.localMarkdown) {
        return 'You deleted this block — a collaborator edited it, and your deletion was kept'
    }
    return 'You both edited this block — your version was kept'
}

export function copyCollaboratorVersion(conflict: NotebookCollaborationConflict): void {
    void copyToClipboard(conflict.remoteMarkdown, "the collaborator's version")
}
