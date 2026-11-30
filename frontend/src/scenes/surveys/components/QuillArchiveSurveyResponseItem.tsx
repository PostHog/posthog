import { IconArchive } from '@posthog/icons'
import { DropdownMenuItem } from '@posthog/quill'

import { useArchiveSurveyResponse } from './useArchiveSurveyResponse'

/** The quill menu row that archives or restores a survey response. */
export function QuillArchiveSurveyResponseItem({
    surveyId,
    responseUuid,
}: {
    surveyId: string
    responseUuid: string
}): JSX.Element {
    const { isArchived, toggleArchived } = useArchiveSurveyResponse(surveyId, responseUuid)

    return (
        <DropdownMenuItem onClick={toggleArchived} data-attr="events-table-archive-survey">
            <IconArchive />
            {isArchived ? 'Unarchive' : 'Archive'} response
        </DropdownMenuItem>
    )
}
