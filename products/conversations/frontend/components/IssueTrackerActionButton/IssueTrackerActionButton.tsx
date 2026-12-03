import { LemonButton, LemonMenu } from '@posthog/lemon-ui'

import { IssueTrackerIcon } from '../IssueTrackerIcon/IssueTrackerIcon'
import type { IssueTrackerIntegration } from '../TicketLinkedIssuesPanel/issueTrackers'

export interface IssueTrackerActionButtonProps {
    integrations: IssueTrackerIntegration[]
    icon: JSX.Element
    label: string
    dataAttr: string
    disabledReason?: string
    onSelect: (integration: IssueTrackerIntegration) => void
}

/** A button for one connected tracker, or a menu to pick the tracker when several are connected. */
export function IssueTrackerActionButton({
    integrations,
    icon,
    label,
    dataAttr,
    disabledReason,
    onSelect,
}: IssueTrackerActionButtonProps): JSX.Element {
    const button = (
        <LemonButton
            size="small"
            type="secondary"
            icon={icon}
            data-attr={dataAttr}
            disabledReason={disabledReason}
            onClick={integrations.length === 1 ? () => onSelect(integrations[0]) : undefined}
        >
            {label}
        </LemonButton>
    )
    if (integrations.length === 1) {
        return button
    }
    return (
        <LemonMenu
            items={integrations.map((integration) => ({
                label: integration.display_name,
                icon: <IssueTrackerIcon kind={integration.kind} />,
                onClick: () => onSelect(integration),
            }))}
        >
            {button}
        </LemonMenu>
    )
}
