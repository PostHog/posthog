import { IconLock } from '@posthog/icons'
import { LemonBanner } from '@posthog/lemon-ui'

import type { TransactionalEmailLogDetailApi } from 'products/messaging/frontend/generated/api.schemas'

import { SentEmailFrame } from '../../Workflows/SentEmailFrame'

export function TransactionalEmailRendered({ email }: { email: TransactionalEmailLogDetailApi }): JSX.Element {
    if (email.sensitive) {
        return (
            <LemonBanner type="info" icon={<IconLock />}>
                This email is marked sensitive, so PostHog keeps no copy of what it contained.
            </LemonBanner>
        )
    }
    if (!email.action_id) {
        return (
            <LemonBanner type="info">
                {email.status === 'queued'
                    ? "This email hasn't gone out yet, so there's no copy of it."
                    : email.status === 'failed'
                      ? "This email wasn't sent, so there's no copy of it."
                      : 'No copy of this email was kept.'}
            </LemonBanner>
        )
    }
    return (
        <section className="border rounded bg-surface-primary overflow-hidden">
            <dl className="ph-no-capture m-0 px-4 py-3 border-b grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
                <dt className="text-secondary">To</dt>
                <dd className="m-0 truncate">{email.recipient}</dd>
                <dt className="text-secondary">Subject</dt>
                <dd className="m-0 font-semibold truncate">{email.subject || '(no subject)'}</dd>
            </dl>
            <div className="h-[70vh] p-2">
                <SentEmailFrame
                    workflowId={email.workflow_id}
                    invocationId={email.message_id}
                    actionId={email.action_id}
                    dataAttr="transactional-email-load-images"
                />
            </div>
        </section>
    )
}
