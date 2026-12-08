import { useActions, useMountedLogic, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus, IconX } from '@posthog/icons'
import { LemonButton, LemonSwitch, LemonTag, Link, Spinner } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IconLink } from 'lib/lemon-ui/icons'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type { TicketExternalReferenceApi } from '../../generated/api.schemas'
import type { Ticket } from '../../types'
import { IssueTrackerActionButton } from '../IssueTrackerActionButton/IssueTrackerActionButton'
import { IssueTrackerIcon } from '../IssueTrackerIcon/IssueTrackerIcon'
import { LinkedPullRequestList } from '../LinkedPullRequestList/LinkedPullRequestList'
import { TicketSidebarPanel } from '../TicketSidebarWidgets/TicketSidebarPanel'
import { ISSUE_TRACKER_KINDS, ISSUE_TRACKER_LABELS, type IssueTrackerIntegration } from './issueTrackers'
import { ISSUE_STATUS_TAG_TYPES } from './linkedIssueStatus'
import { openCreateIssueDialog } from './openCreateIssueDialog'
import { openLinkIssueDialog } from './openLinkIssueDialog'
import { ticketLinkedIssuesLogic } from './ticketLinkedIssuesLogic'

export interface TicketLinkedIssuesPanelProps {
    ticket: Pick<Ticket, 'id' | 'user_access_level'>
}

export function TicketLinkedIssuesPanel({ ticket }: TicketLinkedIssuesPanelProps): JSX.Element {
    const logic = useMountedLogic(ticketLinkedIssuesLogic({ ticketId: ticket.id }))
    const { references, referencesLoading, saving, statusByReferenceId } = useValues(logic)
    const { loadReferences, unlinkIssue, setSharedWithCustomer } = useActions(logic)
    const { currentTeam } = useValues(teamLogic)
    const sharesAllPullRequests = !!currentTeam?.conversations_settings?.share_linked_pull_request_status
    const { getIntegrationsByKind, integrationsLoading } = useValues(integrationsLogic)

    const integrations = getIntegrationsByKind([...ISSUE_TRACKER_KINDS]) as IssueTrackerIntegration[]
    const editDisabledReason =
        getAccessControlDisabledReason(
            AccessControlResourceType.Ticket,
            AccessControlLevel.Editor,
            ticket.user_access_level
        ) ?? (references === null ? 'Loading the linked issues…' : saving ? 'Updating the linked issues…' : undefined)

    const createIssue = (integration: IssueTrackerIntegration): void => {
        // pinned: analytics event name and properties
        posthog.capture('support ticket issue dialog opened', { action: 'create', provider: integration.kind })
        openCreateIssueDialog({
            integration,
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
                    <ul className="flex flex-col gap-2">
                        {references.map((reference: TicketExternalReferenceApi) => {
                            const status = statusByReferenceId[reference.id]
                            return (
                                <li key={reference.id} className="flex flex-col gap-1 min-w-0">
                                    <div className="flex items-center gap-2 min-w-0">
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
                                        <LemonButton
                                            size="xsmall"
                                            icon={<IconX />}
                                            tooltip="Unlink issue. It stays open in the tracker."
                                            aria-label={`Unlink ${reference.external_id}`}
                                            data-attr="ticket-unlink-issue"
                                            disabledReason={editDisabledReason}
                                            onClick={() => unlinkIssue(reference.id)}
                                        />
                                    </div>
                                    <div className="flex flex-col gap-1 pl-6">
                                        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                                            <span className="text-muted-alt">{reference.external_id}</span>
                                            {status ? (
                                                <LemonTag size="small" type={ISSUE_STATUS_TAG_TYPES[status.category]}>
                                                    {status.label}
                                                </LemonTag>
                                            ) : null}
                                            {reference.resource_type === 'pull_request' ? (
                                                <LemonSwitch
                                                    size="xsmall"
                                                    label="Share with customer"
                                                    data-attr="ticket-share-pull-request"
                                                    checked={sharesAllPullRequests || reference.shared_with_customer}
                                                    disabledReason={
                                                        sharesAllPullRequests
                                                            ? 'The project shares every linked pull request. Change this in the support settings.'
                                                            : editDisabledReason
                                                    }
                                                    onChange={(shared) => setSharedWithCustomer(reference.id, shared)}
                                                />
                                            ) : null}
                                        </div>
                                        {status?.pull_requests.length ? (
                                            <LinkedPullRequestList
                                                provider={reference.provider}
                                                pullRequests={status.pull_requests}
                                            />
                                        ) : null}
                                    </div>
                                </li>
                            )
                        })}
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
