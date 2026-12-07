import { Counter } from 'prom-client'

import { HogFlow, HogFlowAction, getInternalEventFilterEventIds } from '~/cdp/schema/hogflow'

// The usage report bills email under this step id as transactional. Same id as in workflows' contracts.py.
export const TRANSACTIONAL_EMAIL_ACTION_ID = 'transactional_email'

// Django refuses new transactional steps outside the API and support classes from this instant on.
export const LEGACY_TRANSACTIONAL_EMAIL_CUTOFF = new Date('2026-12-14T00:00:00Z')

const TRANSACTIONAL_API_ORIGINS: ReadonlySet<string> = new Set(['transactional_emails', 'transactional_email_keys'])

// Mirrors CONVERSATION_ANALYTICS_EVENTS. Only the server writes the internal events topic, so these aren't client-set.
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
    help: 'Transactional claims of email steps sent as marketing, counted once per full flow read or test run on each pod',
})

export type EmailSendProvenance = Partial<Pick<HogFlow, 'origin_product' | 'created_at' | 'trigger'>>

type EmailStepConfig = { template_id?: string; message_category_type?: string } | null | undefined

function isTransactionalApiFlow(provenance: EmailSendProvenance): boolean {
    return TRANSACTIONAL_API_ORIGINS.has(provenance.origin_product ?? '') && provenance.trigger?.type === 'api'
}

function isSupportFlow({ trigger }: EmailSendProvenance): boolean {
    if (trigger?.type !== 'internal-event') {
        return false
    }
    const eventIds = getInternalEventFilterEventIds(trigger.filters)
    return !!eventIds && eventIds.every((eventId) => SUPPORT_EVENTS.has(eventId))
}

function isLegacyFlow(provenance: EmailSendProvenance): boolean {
    const createdAt = provenance.created_at == null ? NaN : new Date(provenance.created_at).getTime()
    return (
        createdAt < LEGACY_TRANSACTIONAL_EMAIL_CUTOFF.getTime() &&
        provenance.origin_product !== 'broadcasts' &&
        !(provenance.trigger && BULK_TRIGGER_TYPES.has(provenance.trigger.type))
    )
}

function keepsTransactionalClaim(provenance: EmailSendProvenance, stepId: string): boolean {
    return (
        (stepId === TRANSACTIONAL_EMAIL_ACTION_ID && isTransactionalApiFlow(provenance)) ||
        isSupportFlow(provenance) ||
        isLegacyFlow(provenance)
    )
}

// Returns a copy rather than changing the input, because callers can pass a cached flow.
export function withServerEmailSendClass<T extends HogFlow>(
    hogFlow: T,
    provenance: EmailSendProvenance = hogFlow,
    verifiedTransactionalStepId?: string
): T {
    // Postgres can hand back an empty `actions` array as an empty object, so a row may hold no array.
    if (!Array.isArray(hogFlow.actions)) {
        return hogFlow
    }
    let changed = false
    const actions = hogFlow.actions.map((action) => {
        const config = action?.config as EmailStepConfig
        const sendsEmail = action?.type === 'email_sandbox' || config?.template_id === 'template-email'
        if (
            !sendsEmail ||
            config?.message_category_type !== 'transactional' ||
            action.id === verifiedTransactionalStepId ||
            keepsTransactionalClaim(provenance, action.id)
        ) {
            return action
        }
        changed = true
        counterTransactionalClaimsDenied.inc()
        return { ...action, config: { ...config, message_category_type: 'marketing' as const } } as HogFlowAction
    })
    return changed ? { ...hogFlow, actions } : hogFlow
}

export const RESERVED_TRANSACTIONAL_STEP_ERROR = `Only the transactional email API can run a step with the id '${TRANSACTIONAL_EMAIL_ACTION_ID}', so this step did not run.`

export function runsReservedTransactionalStep(hogFlow: HogFlow, action: Pick<HogFlowAction, 'id'>): boolean {
    return action.id === TRANSACTIONAL_EMAIL_ACTION_ID && !isTransactionalApiFlow(hogFlow)
}
