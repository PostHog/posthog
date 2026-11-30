import { IconArchive } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useArchiveSurveyResponse } from './useArchiveSurveyResponse'

export interface ArchiveSurveyButtonProps {
    surveyId: string
    responseUuid: string
}

export function ArchiveSurveyButton({ surveyId, responseUuid }: ArchiveSurveyButtonProps): JSX.Element {
    const { isArchived, toggleArchived } = useArchiveSurveyResponse(surveyId, responseUuid)

    return (
        <LemonButton
            onClick={toggleArchived}
            fullWidth
            sideIcon={<IconArchive />}
            data-attr="events-table-archive-survey"
        >
            {isArchived ? 'Unarchive' : 'Archive'} response
        </LemonButton>
    )
}
