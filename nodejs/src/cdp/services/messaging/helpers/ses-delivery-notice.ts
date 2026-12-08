import { UUID } from '~/common/utils/utils'

import { SesEventRecord } from './ses-events'

export const SES_MESSAGE_ID_TAG = 'ph_msg'
export const SES_ATTEMPT_TOKEN_TAG = 'ph_tok'
export const SES_DELIVERY_KEY_TAG = 'ph_dlv'

type AcceptanceRecord = Extract<SesEventRecord, { eventType: 'Send' | 'Delivery' | 'Bounce' }>

export type SesDeliveryNotice = {
    messageId: string
    attemptToken: string
    teamId: number
    providerMessageId: string
    mailTimestamp: Date
    eventType: AcceptanceRecord['eventType']
}

const TEAM_ID = /^[1-9][0-9]{0,9}$/
const MAX_TEAM_ID = 2_147_483_647
const UTC_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$/

export const isProviderAcceptance = (rec: SesEventRecord): rec is AcceptanceRecord =>
    rec.eventType === 'Send' || rec.eventType === 'Delivery' || rec.eventType === 'Bounce'

const uuidTag = (tags: Record<string, string[]> | undefined, name: string): string | null => {
    const values = tags?.[name]
    return values?.length === 1 && UUID.validateString(values[0], false) ? values[0] : null
}

const teamIdOf = (signedTeamId: string): number | null => {
    const teamId = Number(signedTeamId)
    return TEAM_ID.test(signedTeamId) && teamId <= MAX_TEAM_ID ? teamId : null
}

const utcTimestampOf = (value: string): Date | null => {
    const at = new Date(value)
    const dayExists = !Number.isNaN(at.getTime()) && at.toISOString().slice(0, 10) === value.slice(0, 10)
    return UTC_TIMESTAMP.test(value) && dayExists ? at : null
}

export const parseSesDeliveryNotice = (rec: SesEventRecord, signedTeamId: string): SesDeliveryNotice | null => {
    if (!isProviderAcceptance(rec)) {
        return null
    }
    const messageId = uuidTag(rec.mail.tags, SES_DELIVERY_KEY_TAG)
    const attemptToken = uuidTag(rec.mail.tags, SES_ATTEMPT_TOKEN_TAG)
    const teamId = teamIdOf(signedTeamId)
    const providerMessageId = rec.mail.messageId.trim()
    const mailTimestamp = utcTimestampOf(rec.mail.timestamp)
    if (!messageId || !attemptToken || !teamId || !providerMessageId || !mailTimestamp) {
        return null
    }
    return { messageId, attemptToken, teamId, providerMessageId, mailTimestamp, eventType: rec.eventType }
}
