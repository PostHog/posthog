import { ApiError, ApiRequest } from 'lib/api'

import { TeamType } from '~/types'

import { personsEmailsList, personsPushNotificationsList } from 'products/persons/frontend/generated/api'
import { MessageAssetApi } from 'products/persons/frontend/generated/api.schemas'

import { HogFlow } from './hogflows/types'

// Scoped to this product to keep Jest's `--findRelatedTests` selection small —
// lib/api.ts and hogflows/types.ts are both imported by half the app.

export interface MessageAsset {
    invocation_id: string
    action_id: string
    /** Workflow id that sent this email — used by the person Emails tab to navigate back. */
    function_id: string
    /** Workflow name; empty when the workflow has been deleted (fall back to function_id). */
    function_name: string
    /** HogFlowBatchJob id for batch-triggered sends; empty for event-triggered runs. */
    parent_run_id: string
    kind: string
    distinct_id: string
    person_id: string
    recipient: string
    subject: string
    status: string
    sent_at: string
    in_transactional_email_log?: boolean | null
}

export interface MessageAssetsParams {
    parent_run_id?: string
    action_id?: string
    /** Pre-filter to a single invocation — used to deep-link from a log entry to the email that run sent. */
    invocation_id?: string
    distinct_id?: string
    search?: string
    after?: string
    before?: string
    limit?: number
    offset?: number
}

export async function getMessageAssets(
    hogFlowId: HogFlow['id'],
    params: MessageAssetsParams = {}
): Promise<MessageAsset[]> {
    return await new ApiRequest().hogFlow(hogFlowId).withAction('assets').withQueryString(params).get()
}

export interface PersonMessageAssetsParams {
    after?: string
    before?: string
    limit?: number
    offset?: number
}

export async function getPersonMessageAssets(
    teamId: TeamType['id'],
    personId: string,
    params: PersonMessageAssetsParams = {}
): Promise<MessageAsset[]> {
    // The persons viewset accepts both numeric PKs and person UUIDs at runtime; drf-spectacular
    // only sees the numeric case, so the generated helper types `id: number`. Cast at the call
    // boundary rather than at every consumer.
    return await emptyWhenPersonIsMissing(personsEmailsList(String(teamId), personId as unknown as number, params))
}

export async function getPersonPushNotifications(
    teamId: TeamType['id'],
    personId: string,
    params: PersonMessageAssetsParams = {}
): Promise<MessageAsset[]> {
    // Same UUID-vs-numeric-PK cast as getPersonMessageAssets above.
    return await emptyWhenPersonIsMissing(
        personsPushNotificationsList(String(teamId), personId as unknown as number, params)
    )
}

// The persons API answers 404 when the persons store has no row for the person, for example after
// a delete or a merge that the ClickHouse person list has not caught up with. Without that row the
// endpoint cannot look up the person's messages, so the tab shows its empty state, not an error.
async function emptyWhenPersonIsMissing(request: Promise<MessageAssetApi[]>): Promise<MessageAsset[]> {
    try {
        return (await request) as MessageAsset[]
    } catch (error) {
        if (error instanceof ApiError && error.status === 404) {
            return []
        }
        throw error
    }
}

// Same-origin URL — used as an `<iframe src>` so the browser carries session auth.
export function getMessageAssetContentUrl(hogFlowId: HogFlow['id'], invocationId: string, actionId: string): string {
    return new ApiRequest()
        .hogFlow(hogFlowId)
        .withAction('assets/content')
        .withQueryString({ invocation_id: invocationId, action_id: actionId })
        .assembleFullUrl(true)
}
