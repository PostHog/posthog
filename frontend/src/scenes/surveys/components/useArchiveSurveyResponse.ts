import { useActions, useValues } from 'kea'

import { surveyLogic } from '../surveyLogic'

/** Whether a survey response is archived, and the toggle that archives or restores it. */
export function useArchiveSurveyResponse(
    surveyId: string,
    responseUuid: string
): { isArchived: boolean; toggleArchived: () => void } {
    const { archivedResponseUuids } = useValues(surveyLogic({ id: surveyId }))
    const { archiveResponse, unarchiveResponse } = useActions(surveyLogic({ id: surveyId }))

    const isArchived = archivedResponseUuids?.has(responseUuid) ?? false
    const toggleArchived = (): void => {
        if (!responseUuid) {
            return
        }
        if (isArchived) {
            unarchiveResponse(responseUuid)
        } else {
            archiveResponse(responseUuid)
        }
    }
    return { isArchived, toggleArchived }
}
