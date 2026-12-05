import { useValues } from 'kea'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { ReportSpacesDialogContent } from './ReportSpacesDialogContent'
import { reportSpacesDialogLogic } from './reportSpacesDialogLogic'
import type { ReportSpacesDialogSurface } from './spaceReportsAnalytics'

export interface ReportSpacesDialogProps {
    surface: ReportSpacesDialogSurface
}

function ReportSpacesDialogHost({ surface }: ReportSpacesDialogProps): JSX.Element | null {
    const { isOpen, openSurface } = useValues(reportSpacesDialogLogic)

    if (!isOpen || openSurface !== surface) {
        return null
    }
    return <ReportSpacesDialogContent />
}

export function ReportSpacesDialog({ surface }: ReportSpacesDialogProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled) {
        return null
    }
    return <ReportSpacesDialogHost surface={surface} />
}
