import { useActions, useValues } from 'kea'

import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { notebookChangesLogic } from './notebookChangesLogic'
import type { NotebookVisit } from './notebookVisitStorage'

export interface NotebookChangesNotice {
    hasChanges: boolean
    showChanges: boolean
    previousVisit: NotebookVisit | null
    setShowChanges: (show: boolean) => void
    dismissChanges: () => void
}

/** Visits are remembered per user, project and notebook, so the scope needs all three before it can compare. */
export function useNotebookChangesNotice(notebookId: string, markdown: string): NotebookChangesNotice {
    const { user } = useValues(userLogic)
    const { currentTeamId } = useValues(teamLogic)
    const logic = notebookChangesLogic({
        scope: user && currentTeamId ? JSON.stringify([user.id, currentTeamId, notebookId]) : null,
        markdown,
    })
    const { hasChanges, showChanges, previousVisit } = useValues(logic)
    const { setShowChanges, dismissChanges } = useActions(logic)
    return { hasChanges, showChanges, previousVisit, setShowChanges, dismissChanges }
}
