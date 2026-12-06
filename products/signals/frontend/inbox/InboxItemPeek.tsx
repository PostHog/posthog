import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { LemonBanner } from '@posthog/lemon-ui'

import { projectLogic } from 'scenes/projectLogic'
import { SceneExport } from 'scenes/sceneTypes'

import { signalsReportsRetrieve } from 'products/signals/frontend/generated/api'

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
    const { currentProjectId } = useValues(projectLogic)

    useEffect(() => {
        let cancelled = false
        setReport(null)
        setFailed(false)
        signalsReportsRetrieve(String(currentProjectId), reportId)
            .then((loaded) => !cancelled && setReport(loaded as unknown as SignalReport))
            .catch(() => !cancelled && setFailed(true))
        return () => {
            cancelled = true
        }
    }, [currentProjectId, reportId])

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
