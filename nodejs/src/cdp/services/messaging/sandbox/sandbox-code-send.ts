import { HogFlow } from '~/cdp/schema/hogflow'
import { PostgresRouter } from '~/common/utils/db/postgres'

import { IntegrationType } from '../../../types'
import { AcceptedSend } from '../../hogflows/transactional-email'
import { SandboxAuthorization, readSandboxAuthorizations } from './sandbox-authorization'
import { SandboxTenantMirror, admitTenant } from './sandbox-tenant-admission'

export type SandboxCodeSendRefusal =
    | 'sandbox_recipient_not_member'
    | 'sandbox_fields_unsupported'
    | 'sandbox_sender_unavailable'

export const SANDBOX_CODE_SEND_REFUSAL_STATUS: Record<SandboxCodeSendRefusal, number> = {
    sandbox_recipient_not_member: 422,
    sandbox_fields_unsupported: 400,
    sandbox_sender_unavailable: 403,
}

export type CodeSendSender =
    | { kind: 'own' }
    | { kind: 'email_sandbox'; membersCheckedAtSend?: boolean }
    | { kind: 'refused'; refusal: SandboxCodeSendRefusal }

export function senderOfCodeSend(
    teamId: number,
    send: AcceptedSend,
    integration: Pick<IntegrationType, 'team_id' | 'kind'> | null
): CodeSendSender {
    if (integration?.kind !== 'email_sandbox') {
        return { kind: 'own' }
    }
    if (integration.team_id !== teamId) {
        return { kind: 'refused', refusal: 'sandbox_sender_unavailable' }
    }
    const { cc, bcc, replyTo, from, attachments, thread, headers, tags } = send
    if (
        cc?.length ||
        bcc?.length ||
        replyTo?.length ||
        attachments?.length ||
        thread ||
        headers ||
        tags ||
        from?.email ||
        from?.name
    ) {
        return { kind: 'refused', refusal: 'sandbox_fields_unsupported' }
    }
    return { kind: 'email_sandbox' }
}

// The email step of a workflow that sends a transactional email template, as Django writes it.
const TEMPLATE_EMAIL_ACTION_ID = 'transactional_email'

// A template made transactional before its project verified a sender sends from the PostHog test sender. Its sends
// then refuse recipients outside the organization up front, as code sends from the test sender do.
export function senderOfTemplateSend(hogFlow: Pick<HogFlow, 'actions'>): CodeSendSender {
    const onTestSender = hogFlow.actions.some(
        (action) => action.id === TEMPLATE_EMAIL_ACTION_ID && action.type === 'email_sandbox'
    )
    return onTestSender ? { kind: 'email_sandbox' } : { kind: 'own' }
}

// Django sends this for callers that can't read the organization's members, such as an API key that can only send.
export const MEMBER_CHECK_HEADER = 'x-posthog-member-check'

export function withMemberCheckAtSend(sender: CodeSendSender, memberCheckHeader: string | undefined): CodeSendSender {
    return sender.kind === 'email_sandbox' && memberCheckHeader === 'at-send'
        ? { ...sender, membersCheckedAtSend: true }
        : sender
}

export async function refuseSandboxCodeSends(
    db: PostgresRouter,
    {
        enabled,
        teamId,
        recipients,
        tenantName,
    }: { enabled: boolean; teamId: number; recipients: string[]; tenantName: string }
): Promise<(SandboxCodeSendRefusal | null)[]> {
    if (!enabled) {
        return recipients.map(() => 'sandbox_sender_unavailable')
    }
    const authorizations = await readSandboxAuthorizations(db, {
        teamId,
        recipients: recipients.map((recipient) => recipient.trim()),
        tenantName,
    })
    return authorizations.map(refusalOf)
}

function refusalOf(authorization: SandboxAuthorization): SandboxCodeSendRefusal | null {
    if (!authorization.ok) {
        switch (authorization.reason) {
            case 'not_member':
            case 'ambiguous_member':
                return authorization.tenant && tenantPaused(authorization.tenant)
                    ? 'sandbox_sender_unavailable'
                    : 'sandbox_recipient_not_member'
            case 'organization_blocked':
            case 'team_not_found':
                return 'sandbox_sender_unavailable'
            case 'authorization_unavailable':
                return null
        }
    }
    return tenantPaused(authorization.tenant) ? 'sandbox_sender_unavailable' : null
}

function tenantPaused(mirror: SandboxTenantMirror): boolean {
    const tenant = admitTenant(mirror, new Date())
    return !tenant.ok && tenant.reason === 'tenant_paused'
}

export type TestSenderMembership = 'member' | 'not_member' | 'unavailable'
export type TestSenderMembershipCheck = (teamId: number, recipients: string[]) => Promise<TestSenderMembership>

export function testSenderMembershipCheck(db: PostgresRouter, tenantName: string): TestSenderMembershipCheck {
    return async (teamId, recipients) => {
        const authorizations = await readSandboxAuthorizations(db, { teamId, recipients, tenantName })
        // A member's stored address must be the exact delivered address, since a mail server can treat case as distinct.
        if (
            authorizations.every(
                (authorization, i) => authorization.ok && authorization.storedAddress === recipients[i]
            )
        ) {
            return 'member'
        }
        return authorizations.some(
            (authorization) => !authorization.ok && authorization.reason === 'authorization_unavailable'
        )
            ? 'unavailable'
            : 'not_member'
    }
}
