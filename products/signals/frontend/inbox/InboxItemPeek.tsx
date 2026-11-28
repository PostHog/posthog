import { useEffect, useState } from 'react'

import { LemonBanner } from '@posthog/lemon-ui'

import api from 'lib/api'
import { SceneExport } from 'scenes/sceneTypes'

import { ScoutDetailView } from './components/config/scouts/ScoutDetailView'
import { ReportDetail, ReportDetailSkeleton } from './components/detail/ReportDetail'
import { SignalReport } from './types'

interface InboxItemPeekProps {
    reportId?: string
    skillName?: string
}

function ReportPeek({ reportId }: { reportId: string }): JSX.Element {
    const [report, setReport] = useState<SignalReport | null>(null)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        let cancelled = false
        setReport(null)
        setFailed(false)
        api.signalReports
            .get(reportId)
            .then((loaded) => !cancelled && setReport(loaded))
            .catch(() => !cancelled && setFailed(true))
        return () => {
            cancelled = true
        }
    }, [reportId])

    if (failed) {
        return <LemonBanner type="error">This report could not be loaded.</LemonBanner>
    }
    if (!report) {
        return <ReportDetailSkeleton />
    }
    return <ReportDetail key={report.id} report={report} />
}

// The inbox scene reads its report and scout from the URL through one unkeyed logic, so it cannot render a second time.
export function InboxItemPeek({ reportId, skillName }: InboxItemPeekProps): JSX.Element | null {
    if (skillName) {
        return <ScoutDetailView skillName={skillName} />
    }
    if (reportId) {
        return <ReportPeek reportId={reportId} />
    }
    return null
}

export const scene: SceneExport<InboxItemPeekProps> = {
    component: InboxItemPeek,
    paramsToProps: ({ params: { reportId, skillName } }) => ({ reportId, skillName }),
}
