import { useActions, useValues } from 'kea'

import { LemonSwitch } from '@posthog/lemon-ui'

import { useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { organizationLogic } from 'scenes/organizationLogic'
import { QuillSettingSwitch } from 'scenes/settings/components/QuillSettingSwitch'

export function OrganizationSupportAccess(): JSX.Element {
    const { currentOrganization, currentOrganizationLoading } = useValues(organizationLogic)
    const { updateOrganization } = useActions(organizationLogic)
    const disabledReason = useRestrictedArea({ minimumAccessLevel: OrganizationMembershipLevel.Admin })
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    const switchProps = {
        label: 'Allow support to log in as members',
        checked: currentOrganization?.allow_impersonation ?? true,
        disabled: currentOrganizationLoading,
        disabledReason,
    }
    const handleChange = (allow_impersonation: boolean): void => updateOrganization({ allow_impersonation })

    return todayRailNav ? (
        <QuillSettingSwitch {...switchProps} dataAttr="org-allow-impersonation-toggle" onCheckedChange={handleChange} />
    ) : (
        <LemonSwitch {...switchProps} data-attr="org-allow-impersonation-toggle" onChange={handleChange} bordered />
    )
}
