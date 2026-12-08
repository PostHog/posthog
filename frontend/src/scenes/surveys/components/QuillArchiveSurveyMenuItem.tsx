import { useActions, useValues } from 'kea'

import { IconArchive } from '@posthog/icons'
import { DropdownMenuItem } from '@posthog/quill'

import { surveyLogic } from '../surveyLogic'
import type { ArchiveSurveyButtonProps } from './ArchiveSurveyButton'

export function QuillArchiveSurveyMenuItem({ surveyId, responseUuid }: ArchiveSurveyButtonProps): JSX.Element {
    const { archivedResponseUuids } = useValues(surveyLogic({ id: surveyId }))
    const { archiveResponse, unarchiveResponse } = useActions(surveyLogic({ id: surveyId }))

    const isArchived = archivedResponseUuids?.has(responseUuid) ?? false

    return (
        <DropdownMenuItem
            onClick={() => (isArchived ? unarchiveResponse(responseUuid) : archiveResponse(responseUuid))}
            data-attr="events-table-archive-survey"
        >
            <IconArchive />
            <span>{isArchived ? 'Unarchive response' : 'Archive response'}</span>
        </DropdownMenuItem>
    )
}
