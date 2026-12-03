import { useActions, useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
import { LemonSwitch } from '@posthog/lemon-ui'

import { PayGateMini } from 'lib/components/PayGateMini/PayGateMini'
import { useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { organizationLogic } from 'scenes/organizationLogic'
import { QuillSettingSwitch } from 'scenes/settings/components/QuillSettingSwitch'
import { userLogic } from 'scenes/userLogic'

import { AvailableFeature } from '~/types'

import { MembersInOtherOrganizations } from './MembersInOtherOrganizations'
import { QuillMembersInOtherOrganizations } from './QuillMembersInOtherOrganizations'

const LABEL = 'Limit members to this organization'
const HELP =
    "Members can't join or create other organizations, and people who belong to another organization can't join this one. Members who already belong to other organizations keep those memberships."

export function ExclusiveMembershipSetting(): JSX.Element {
    const { currentOrganization } = useValues(organizationLogic)
    const { updateOrganization } = useActions(organizationLogic)
    const { hasAvailableFeature } = useValues(userLogic)
    const adminRestrictionReason = useRestrictedArea({ minimumAccessLevel: OrganizationMembershipLevel.Admin })
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    // PayGateMini falls through to its children when billing carries no metadata for the feature.
    const entitled = hasAvailableFeature(AvailableFeature.MEMBER_GOVERNANCE)
    const enabled = !!currentOrganization?.enforce_exclusive_membership

    const handleChange = (enforce_exclusive_membership: boolean): void => {
        if (!enforce_exclusive_membership) {
            updateOrganization({ enforce_exclusive_membership })
            return
        }
        LemonDialog.open({
            title: 'Limit members to this organization?',
            description:
                "Members won't be able to join or create other organizations. People who belong to another organization won't be able to join this one until they leave it. Members who already belong to other organizations keep those memberships.",
            primaryButton: {
                children: 'Limit members',
                onClick: () => updateOrganization({ enforce_exclusive_membership }),
            },
            secondaryButton: { children: 'Cancel' },
        })
    }

    return (
        <PayGateMini feature={AvailableFeature.MEMBER_GOVERNANCE} featureDetail="organization-exclusive-membership">
            {entitled ? (
                <div className="flex flex-col gap-4">
                    {todayRailNav ? (
                        <QuillSettingSwitch
                            label={LABEL}
                            help={HELP}
                            dataAttr="org-exclusive-membership-toggle"
                            checked={enabled}
                            onCheckedChange={handleChange}
                            disabledReason={adminRestrictionReason}
                        />
                    ) : (
                        <LemonSwitch
                            label={
                                <span>
                                    {LABEL}{' '}
                                    <Tooltip title={HELP}>
                                        <IconInfo className="mr-1" />
                                    </Tooltip>
                                </span>
                            }
                            bordered
                            data-attr="org-exclusive-membership-toggle"
                            checked={enabled}
                            onChange={handleChange}
                            disabledReason={adminRestrictionReason}
                        />
                    )}
                    {enabled && (todayRailNav ? <QuillMembersInOtherOrganizations /> : <MembersInOtherOrganizations />)}
                </div>
            ) : null}
        </PayGateMini>
    )
}
