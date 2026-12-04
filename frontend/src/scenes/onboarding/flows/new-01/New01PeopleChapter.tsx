import { useValues } from 'kea'

import { Button } from '@posthog/quill'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { New01SetupAction } from './New01SetupAction'

export function New01PeopleChapter(): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const supportDisabledReason = useRestrictedArea({
        scope: RestrictionScope.Organization,
        minimumAccessLevel: OrganizationMembershipLevel.Admin,
    })

    return (
        <div className="space-y-6">
            <div>
                <h2 className="text-lg">Connect activity to people</h2>
                <p className="text-secondary">
                    Call identify with a stable user ID when someone signs in. This ties visits to a person profile, so
                    you can see their history and group people into cohorts based on what they do.
                </p>
                <Button
                    variant="link"
                    render={<LinkPrimitive to="https://posthog.com/docs/product-analytics/identify" target="_blank" />}
                    data-attr="new-01-identity-guide"
                >
                    Set up user identification
                </Button>
            </div>
            <div>
                <New01SetupAction
                    title="Surveys"
                    description="Ask users for feedback in your app to learn why they take an action or get stuck. Set whether surveys can appear and choose how they look."
                    label="Configure surveys"
                    to={urls.settings('environment-surveys')}
                    dataAttr="new-01-configure-surveys"
                    resourceType={AccessControlResourceType.Project}
                    accessLevel={AccessControlLevel.Admin}
                />
                <New01SetupAction
                    title="Support"
                    description="See a customer’s product activity alongside their support messages, so your team can see what happened before replying."
                    label="Configure support"
                    to={urls.supportSettings()}
                    dataAttr="new-01-configure-support"
                    disabledReason={supportDisabledReason}
                    status={{
                        state: !currentTeam
                            ? 'loading'
                            : currentTeam.conversations_enabled
                              ? 'has-data'
                              : 'needs-setup',
                        label: 'Support enabled',
                    }}
                />
            </div>
        </div>
    )
}
