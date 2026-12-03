import { useActions, useValues } from 'kea'

import { LemonSwitch } from '@posthog/lemon-ui'

import { signalTeamConfigLogic } from '../../logics/signalTeamConfigLogic'
import { AutonomySettingRow } from './AutonomySettingRow'

/** The one inactivity window the API accepts. 0 turns the setting off. */
const INACTIVE_REPORT_CLOSE_DAYS = 14

export function InactiveReportsRow(): JSX.Element {
    const { autoCloseInactiveReports, teamConfigUpdating } = useValues(signalTeamConfigLogic)
    const { patchTeamConfig } = useActions(signalTeamConfigLogic)

    return (
        <AutonomySettingRow
            title="Close inactive reports"
            description={`Dismiss reports that had no activity for ${INACTIVE_REPORT_CLOSE_DAYS} days and close their open PRs, unless a person claimed the work. A new signal, an agent update, a view, or PR activity keeps a report open. You can restore a dismissed report.`}
            control={
                <LemonSwitch
                    checked={autoCloseInactiveReports}
                    loading={teamConfigUpdating}
                    onChange={(enabled) =>
                        patchTeamConfig({
                            auto_close_inactive_reports_after_days: enabled ? INACTIVE_REPORT_CLOSE_DAYS : 0,
                        })
                    }
                    aria-label={`Close reports that had no activity for ${INACTIVE_REPORT_CLOSE_DAYS} days`}
                    data-attr="signals-auto-close-inactive-reports"
                />
            }
        />
    )
}
