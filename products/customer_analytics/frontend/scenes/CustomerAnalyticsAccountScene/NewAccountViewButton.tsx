import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconChevronDown, IconPencil, IconPlus } from '@posthog/icons'
import {
    Button,
    ButtonGroup,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { urls } from 'scenes/urls'

import { newAccountViewDialogLogic } from './newAccountViewDialogLogic'

interface NewAccountViewButtonProps {
    projectId: number
    accountId: string
}

export function NewAccountViewButton({ projectId, accountId }: NewAccountViewButtonProps): JSX.Element {
    const logic = newAccountViewDialogLogic({ projectId, accountId })
    const { creatingTemplateId } = useValues(logic)
    const { openDialog } = useActions(logic)
    const { push } = useActions(router)
    const manageTemplatesRestriction = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const creatingReason = creatingTemplateId ? 'Creating a view' : undefined

    return (
        <ButtonGroup>
            <Button
                variant="primary"
                onClick={openDialog}
                disabledReason={creatingReason}
                data-attr="account-dashboard-new-view"
            >
                <IconPlus />
                New view
            </Button>
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button
                            variant="primary"
                            size="icon"
                            aria-label="More account view options"
                            data-attr="account-dashboard-new-view-dropdown"
                        />
                    }
                >
                    <IconChevronDown />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="min-w-64">
                    <DropdownMenuItem
                        onClick={openDialog}
                        disabledReason={creatingReason}
                        description="Start blank or from a template"
                        data-attr="account-dashboard-new-view-menu-item"
                    >
                        <IconPlus />
                        New view
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                        onClick={() => push(urls.customerAnalyticsConfiguration('customer-analytics-accounts'))}
                        disabledReason={
                            manageTemplatesRestriction ? 'Only project admins can manage templates.' : undefined
                        }
                        description="Edit, delete or assign templates to roles"
                        data-attr="account-dashboard-manage-templates"
                    >
                        <IconPencil />
                        Manage templates
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </ButtonGroup>
    )
}
