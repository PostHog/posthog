import { useActions, useMountedLogic, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus, IconX } from '@posthog/icons'
import { LemonButton, Link, Spinner } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IconLink } from 'lib/lemon-ui/icons'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { TicketExternalReferenceApi } from '../../generated/api.schemas'
import { IssueTrackerActionButton } from '../IssueTrackerActionButton/IssueTrackerActionButton'
import { IssueTrackerIcon } from '../IssueTrackerIcon/IssueTrackerIcon'
import { TicketSidebarPanel } from '../TicketSidebarWidgets/TicketSidebarPanel'
import { ISSUE_TRACKER_KINDS, ISSUE_TRACKER_LABELS, type IssueTrackerIntegration } from './issueTrackers'
import { openCreateIssueDialog } from './openCreateIssueDialog'
import { openLinkIssueDialog } from './openLinkIssueDialog'
import { ticketLinkedIssuesLogic } from './ticketLinkedIssuesLogic'

export interface TicketLinkedIssuesPanelProps {
    ticketId: string
    /** Prefills the title of a new issue, such as the email subject. */
    defaultIssueTitle: string
    userAccessLevel?: AccessControlLevel
}

/** Issues in GitHub, GitLab, Linear or Jira linked to the ticket, with actions to create or link one. */
export function TicketLinkedIssuesPanel({
    ticketId,
    defaultIssueTitle,
    userAccessLevel,
}: TicketLinkedIssuesPanelProps): JSX.Element {
    const logic = useMountedLogic(ticketLinkedIssuesLogic({ ticketId }))
    const { references, referencesLoading, saving } = useValues(logic)
    const { loadReferences, unlinkIssue } = useActions(logic)
    const { getIntegrationsByKind, integrationsLoading } = useValues(integrationsLogic)

    const integrations = getIntegrationsByKind([...ISSUE_TRACKER_KINDS]) as IssueTrackerIntegration[]
    const editDisabledReason =
        getAccessControlDisabledReason(AccessControlResourceType.Ticket, AccessControlLevel.Editor, userAccessLevel) ??
        (saving ? 'Updating the linked issues…' : undefined)

    const createIssue = (integration: IssueTrackerIntegration): void => {
        // pinned: analytics event name and properties
        posthog.capture('support ticket issue dialog opened', { action: 'create', provider: integration.kind })
        openCreateIssueDialog({
            integration,
            defaultTitle: defaultIssueTitle,
            onSubmit: async (create) => {
                await logic.asyncActions.createIssue({ integrationId: integration.id, create })
                if (logic.values.saveError) {
                    throw logic.values.saveError
                }
            },
        })
    }

    const linkIssue = (integration: IssueTrackerIntegration): void => {
        // pinned: analytics event name and properties
        posthog.capture('support ticket issue dialog opened', { action: 'link', provider: integration.kind })
        openLinkIssueDialog({
            integration,
            onSubmit: async (issue) => {
                await logic.asyncActions.linkIssue({
                    integrationId: integration.id,
                    link: issue.external_context,
                    title: issue.title,
                })
                if (logic.values.saveError) {
                    throw logic.values.saveError
                }
            },
        })
    }

    return (
        <TicketSidebarPanel
            title="Linked issues"
            meta={references?.length ? `(${references.length})` : undefined}
            defaultOpen
        >
            <div className="flex flex-col gap-2">
                {references === null ? (
                    referencesLoading ? (
                        <Spinner className="text-muted-alt" />
                    ) : (
                        <div className="flex items-center justify-between gap-2 text-xs">
                            <span className="text-muted-alt">Couldn't load the linked issues.</span>
                            <LemonButton size="xsmall" type="secondary" onClick={() => loadReferences()}>
                                Try again
                            </LemonButton>
                        </div>
                    )
                ) : references.length === 0 ? (
                    <div className="text-muted-alt text-xs">No issues are linked to this ticket.</div>
                ) : (
                    <ul className="flex flex-col gap-1">
                        {references.map((reference: TicketExternalReferenceApi) => (
                            <li key={reference.id} className="flex items-center gap-2 min-w-0">
                                <IssueTrackerIcon kind={reference.provider} />
                                <Link
                                    to={reference.url}
                                    target="_blank"
                                    className="flex-1 min-w-0 truncate text-xs"
                                    title={reference.title || reference.external_id}
                                    data-attr="ticket-linked-issue"
                                    onClick={() => {
                                        // pinned: analytics event name and properties
                                        posthog.capture('support ticket linked issue clicked', {
                                            provider: reference.provider,
                                        })
                                    }}
                                >
                                    {reference.title || ISSUE_TRACKER_LABELS[reference.provider]}
                                </Link>
                                <span className="text-muted-alt text-xs shrink-0">{reference.external_id}</span>
                                <LemonButton
                                    size="xsmall"
                                    icon={<IconX />}
                                    tooltip="Unlink issue. It stays open in the tracker."
                                    aria-label={`Unlink ${reference.external_id}`}
                                    data-attr="ticket-unlink-issue"
                                    disabledReason={editDisabledReason}
                                    onClick={() => unlinkIssue(reference.id)}
                                />
                            </li>
                        ))}
                    </ul>
                )}
                {integrationsLoading ? null : integrations.length === 0 ? (
                    <div className="text-xs text-muted-alt">
                        Connect GitHub, GitLab, Linear or Jira in{' '}
                        <Link to={urls.settings('project-integrations')} target="_blank">
                            project integrations
                        </Link>{' '}
                        to create or link issues.
                    </div>
                ) : (
                    <div className="flex flex-wrap gap-2">
                        <IssueTrackerActionButton
                            integrations={integrations}
                            icon={<IconPlus />}
                            label="Create issue"
                            dataAttr="ticket-create-issue"
                            disabledReason={editDisabledReason}
                            onSelect={createIssue}
                        />
                        <IssueTrackerActionButton
                            integrations={integrations}
                            icon={<IconLink />}
                            label="Link existing issue"
                            dataAttr="ticket-link-issue"
                            disabledReason={editDisabledReason}
                            onSelect={linkIssue}
                        />
                    </div>
                )}
            </div>
        </TicketSidebarPanel>
    )
}
