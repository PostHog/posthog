import { IconArchive } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillArchiveSurveyButton } from './QuillArchiveSurveyButton'
import { useArchiveSurveyResponse } from './useArchiveSurveyResponse'

export interface ArchiveSurveyButtonProps {
    surveyId: string
    responseUuid: string
}

export function ArchiveSurveyButton({ surveyId, responseUuid }: ArchiveSurveyButtonProps): JSX.Element {
    const { isArchived, toggleArchived } = useArchiveSurveyResponse(surveyId, responseUuid)
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        // Rendered as a row of the query table's quill row menu.
        return <QuillArchiveSurveyButton surveyId={surveyId} responseUuid={responseUuid} />
    }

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
