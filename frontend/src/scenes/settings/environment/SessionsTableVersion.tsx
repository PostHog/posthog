import { useActions, useValues } from 'kea'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { LemonRadioOption } from 'lib/lemon-ui/LemonRadio'
import { eventUsageLogic } from 'lib/utils/eventUsageLogic'
import { teamLogic } from 'scenes/teamLogic'

import { HogQLQueryModifiers } from '~/queries/schema/schema-general'

import { TeamSettingRadio } from '../components/TeamSettingRadio'

type SessionTableVersionType = NonNullable<HogQLQueryModifiers['sessionTableVersion']>

const SESSION_TABLE_VERSION_OPTIONS: LemonRadioOption<SessionTableVersionType>[] = [
    { value: 'auto', label: 'Auto' },
    { value: 'v1', label: 'Version 1' },
    { value: 'v2', label: 'Version 2' },
    { value: 'v3', label: 'Version 3' },
]

export function SessionsTableVersion(): JSX.Element {
    const { reportSessionTableVersionUpdated } = useActions(eventUsageLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const { currentTeam } = useValues(teamLogic)
    // Version 1 is retired. It stays listed only for a project that has it saved, so the radio can show that value.
    const hasVersion1Saved = currentTeam?.modifiers?.sessionTableVersion === 'v1'
    const sessionTableVersionOptions = SESSION_TABLE_VERSION_OPTIONS.filter(
        (o) => o.value !== 'v1' || hasVersion1Saved
    ).map((o) => ({
        ...o,
        disabledReason: restrictedReason ?? undefined,
    }))

    return (
        <TeamSettingRadio
            field="modifiers.sessionTableVersion"
            options={sessionTableVersionOptions}
            defaultValue="auto"
            onSave={reportSessionTableVersionUpdated}
            disabledReason={restrictedReason}
        />
    )
}
