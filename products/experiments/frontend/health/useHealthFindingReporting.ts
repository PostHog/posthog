import { useActions, useValues } from 'kea'
import { useCallback, useEffect } from 'react'

import { experimentLogic } from 'scenes/experiments/experimentLogic'

import type {
    ExperimentHealthFinding,
    ExperimentHealthFindingActionKind,
    ExperimentHealthFindingOpenKind,
    ExperimentHealthFindingRating,
} from './experimentHealthFindingEvents'

export interface HealthFindingReporters {
    reportOpened: (openKind: ExperimentHealthFindingOpenKind) => void
    reportActedOn: (actionKind: ExperimentHealthFindingActionKind) => void
    reportRated: (rating: ExperimentHealthFindingRating) => void
    reportNoteSent: (note: string) => void
}

/**
 * Reports a finding of the experiment while the caller has it on screen, and returns the reporters
 * for a reader's use of it. Pass null while the experiment has no such finding: the reporters then
 * do nothing. Pass `isShown` as false while the finding exists and the caller shows no sign of it.
 */
export function useHealthFindingReporting(
    finding: ExperimentHealthFinding | null,
    isShown: boolean = true
): HealthFindingReporters {
    const { experimentLoadCount } = useValues(experimentLogic)
    const {
        reportHealthFindingShown,
        reportHealthFindingOpened,
        reportHealthFindingActedOn,
        reportHealthFindingRated,
        reportHealthFindingNoteSent,
    } = useActions(experimentLogic)
    const code = finding?.code
    const subcode = finding?.subcode
    const severity = finding?.severity
    const reason = finding?.reason

    useEffect(() => {
        if (code && isShown) {
            reportHealthFindingShown({ code, subcode, severity, reason })
        }
    }, [code, subcode, severity, reason, isShown, experimentLoadCount, reportHealthFindingShown])

    const reportOpened = useCallback(
        (openKind: ExperimentHealthFindingOpenKind): void => {
            if (code) {
                reportHealthFindingOpened({ code, subcode, severity, reason }, openKind)
            }
        },
        [code, subcode, severity, reason, reportHealthFindingOpened]
    )

    const reportActedOn = useCallback(
        (actionKind: ExperimentHealthFindingActionKind): void => {
            if (code) {
                reportHealthFindingActedOn({ code, subcode, severity, reason }, actionKind)
            }
        },
        [code, subcode, severity, reason, reportHealthFindingActedOn]
    )

    const reportRated = useCallback(
        (rating: ExperimentHealthFindingRating): void => {
            if (code) {
                reportHealthFindingRated({ code, subcode, severity, reason }, rating)
            }
        },
        [code, subcode, severity, reason, reportHealthFindingRated]
    )

    const reportNoteSent = useCallback(
        (note: string): void => {
            if (code) {
                reportHealthFindingNoteSent({ code, subcode, severity, reason }, note)
            }
        },
        [code, subcode, severity, reason, reportHealthFindingNoteSent]
    )

    return { reportOpened, reportActedOn, reportRated, reportNoteSent }
}
