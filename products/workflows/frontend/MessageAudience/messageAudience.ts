import posthog from 'posthog-js'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { uuid } from 'lib/utils/dom'

import {
    AccessControlLevel,
    AccessControlResourceType,
    AnyPropertyFilter,
    PropertyFilterType,
    PropertyOperator,
} from '~/types'

import type { MessagingCtaDestination } from '../../mcp/messagingPlacements'
import { urlForNewBroadcastWithAudience } from '../Broadcasts/broadcastAudiencePrefill'
import type { EmailDraftRequestApi } from '../generated/api.schemas'
import { type WorkflowTriggerConfig, urlForNewWorkflowWithTrigger } from '../Workflows/workflowTriggerPrefill'
import { MessageDraft } from './messageDrafts'

export type MessageAudienceDestination = 'broadcast' | 'workflow'

export interface MessageAudience {
    properties: AnyPropertyFilter[]
    source: string
    broadcastName?: string
    workflowTrigger?: WorkflowTriggerConfig
    broadcastEmail?: MessageDraft
    workflowEmail?: MessageDraft
    sourceRecord?: string
    draftSource?: EmailDraftRequestApi
}

export function cohortAudienceProperties(cohort: { id: number; name?: string | null }): AnyPropertyFilter[] {
    return [
        {
            key: 'id',
            type: PropertyFilterType.Cohort,
            value: cohort.id,
            operator: PropertyOperator.In,
            cohort_name: cohort.name ?? undefined,
        },
    ]
}

export function messageAudienceUrl(
    audience: MessageAudience,
    destination: MessageAudienceDestination,
    attemptId?: string
): string {
    if (destination === 'broadcast') {
        return urlForNewBroadcastWithAudience({
            properties: audience.properties,
            name: audience.broadcastName,
            source: audience.source,
            sourceRecord: audience.sourceRecord,
            email: audience.broadcastEmail,
            draftSource: audience.draftSource,
            attemptId,
        })
    }
    return urlForNewWorkflowWithTrigger(
        audience.workflowTrigger ?? { type: 'batch', filters: { properties: audience.properties } },
        audience.source,
        audience.workflowEmail,
        audience.draftSource,
        attemptId
    )
}

export function captureMessageAudienceClicked(
    source: string,
    destination: MessagingCtaDestination,
    attemptId: string = uuid()
): string {
    // pinned: analytics event name
    posthog.capture('message audience clicked', { source, destination, attempt_id: attemptId })
    return attemptId
}

export function captureMessageAudienceWarningsShown(
    source: string,
    destination: MessageAudienceDestination,
    attemptId: string,
    warnings: string[]
): void {
    // pinned: analytics event name
    posthog.capture('message audience warnings shown', { source, destination, attempt_id: attemptId, warnings })
}

export function messageAudienceAccessDisabledReason(): string | null {
    return getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor)
}
