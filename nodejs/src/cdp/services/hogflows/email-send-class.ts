import { Counter } from 'prom-client'

import { HogFlow, HogFlowAction, getInternalEventFilterEventIds } from '~/cdp/schema/hogflow'

// The usage report bills email under this step id as transactional. Kept in sync with
// TRANSACTIONAL_EMAIL_ACTION_ID in products/workflows/backend/facade/contracts.py.
export const TRANSACTIONAL_EMAIL_ACTION_ID = 'transactional_email'

// Django refuses new transactional steps outside the API and support classes from this instant on.
export const LEGACY_TRANSACTIONAL_EMAIL_CUTOFF = new Date('2026-12-14T00:00:00Z')

const TRANSACTIONAL_API_ORIGINS: ReadonlySet<string> = new Set(['transactional_emails', 'transactional_email_keys'])

// Kept in sync with CONVERSATION_ANALYTICS_EVENTS in products/conversations/backend/events.py.
// Only the server writes the internal events topic, so a support event there is not client-set.
const SUPPORT_EVENTS: ReadonlySet<string> = new Set([
    '$conversation_ticket_created',
    '$conversation_ticket_status_changed',
    '$conversation_ticket_priority_changed',
    '$conversation_ticket_assigned',
    '$conversation_ticket_tag_added',
    '$conversation_message_sent',
    '$conversation_private_message_sent',
    '$conversation_message_received',
])

const BULK_TRIGGER_TYPES: ReadonlySet<HogFlow['trigger']['type']> = new Set(['batch', 'schedule'])

const counterTransactionalClaimsDenied = new Counter({
    name: 'cdp_hogflow_email_transactional_claims_denied',
    help: 'Email steps that claim the transactional category outside the API, support and legacy classes, so they send as marketing',
})

type EmailSendClass = 'api' | 'support' | 'legacy' | 'marketing'

type EmailAction = Extract<HogFlowAction, { type: 'function_email' | 'email_sandbox' }>

function isTransactionalApiFlow(hogFlow: Pick<HogFlow, 'origin_product' | 'trigger'>): boolean {
    return TRANSACTIONAL_API_ORIGINS.has(hogFlow.origin_product ?? '') && hogFlow.trigger?.type === 'api'
}

function isSupportFlow(hogFlow: HogFlow): boolean {
    if (hogFlow.trigger?.type !== 'internal-event') {
        return false
    }
    const eventIds = getInternalEventFilterEventIds(hogFlow.trigger.filters)
    return !!eventIds && eventIds.every((eventId) => SUPPORT_EVENTS.has(eventId))
}

function isLegacyFlow(hogFlow: HogFlow): boolean {
    const createdAt = hogFlow.created_at == null ? NaN : new Date(hogFlow.created_at).getTime()
    return (
        createdAt < LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() &&
        hogFlow.origin_product !== 'broadcasts' &&
        !BULK_TRIGGER_TYPES.has(hogFlow.trigger?.type)
    )
}

function emailSendClass(hogFlow: HogFlow, action: EmailAction): EmailSendClass {
    if (action.id === TRANSACTIONAL_EMAIL_ACTION_ID && isTransactionalApiFlow(hogFlow)) {
        return 'api'
    }
    if (action.config.message_category_type !== 'transactional') {
        return 'marketing'
    }
    if (isSupportFlow(hogFlow)) {
        return 'support'
    }
    return isLegacyFlow(hogFlow) ? 'legacy' : 'marketing'
}

// Returns a copy rather than changing the input, because callers can pass a cached flow.
export function withServerEmailSendClass<T extends HogFlow>(hogFlow: T): T {
    // Postgres can hand back an empty `actions` array as an empty object, so a row may hold no array.
    if (!Array.isArray(hogFlow.actions)) {
        return hogFlow
    }
    let changed = false
    const actions = hogFlow.actions.map((action) => {
        if (
            (action.type !== 'function_email' && action.type !== 'email_sandbox') ||
            action.config.message_category_type !== 'transactional' ||
            emailSendClass(hogFlow, action) !== 'marketing'
        ) {
            return action
        }
        changed = true
        counterTransactionalClaimsDenied.inc()
        return { ...action, config: { ...action.config, message_category_type: 'marketing' as const } }
    })
    return changed ? { ...hogFlow, actions } : hogFlow
}

export const RESERVED_TRANSACTIONAL_STEP_ERROR = `Only the transactional email API can run a step with the id '${TRANSACTIONAL_EMAIL_ACTION_ID}', so this step did not run.`

export function runsReservedTransactionalStep(hogFlow: HogFlow, action: Pick<HogFlowAction, 'id'>): boolean {
    return action.id === TRANSACTIONAL_EMAIL_ACTION_ID && !isTransactionalApiFlow(hogFlow)
}
