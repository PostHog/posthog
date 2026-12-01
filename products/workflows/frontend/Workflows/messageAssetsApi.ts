import { ApiRequest } from 'lib/api'

import { TeamType } from '~/types'

import { personsEmailsList, personsPushNotificationsList } from 'products/persons/frontend/generated/api'
import { MessageAssetApi } from 'products/persons/frontend/generated/api.schemas'

import { HogFlow } from './hogflows/types'

export interface MessageAsset {
    invocation_id: string
    action_id: string
    function_id: string
    function_name: string
    parent_run_id: string
    kind: string
    distinct_id: string
    person_id: string
    recipient: string
    subject: string
    status: string
    sent_at: string
}

export interface MessageAssetsParams {
    parent_run_id?: string
    action_id?: string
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
    const rows: MessageAssetApi[] = await personsEmailsList(String(teamId), personId as unknown as number, params)
    return rows as MessageAsset[]
}

export async function getPersonPushNotifications(
    teamId: TeamType['id'],
    personId: string,
    params: PersonMessageAssetsParams = {}
): Promise<MessageAsset[]> {
    const rows: MessageAssetApi[] = await personsPushNotificationsList(
        String(teamId),
        personId as unknown as number,
        params
    )
    return rows as MessageAsset[]
}

export function getMessageAssetContentUrl(hogFlowId: HogFlow['id'], invocationId: string, actionId: string): string {
    return new ApiRequest()
        .hogFlow(hogFlowId)
        .withAction('assets/content')
        .withQueryString({ invocation_id: invocationId, action_id: actionId })
        .assembleFullUrl(true)
}
