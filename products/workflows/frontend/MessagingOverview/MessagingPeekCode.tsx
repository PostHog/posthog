import { useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { workflowTrigger } from './messagingMetrics'
import { messagingPeekLogic } from './messagingPeekLogic'

export function MessagingPeekCode({ message }: { message: MessagingMessageApi }): JSX.Element {
    const { workflow } = useValues(messagingPeekLogic)
    const trigger = workflow ? workflowTrigger(workflow.trigger) : null

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-overview-peek-code">
            <div className="flex flex-col gap-1">
                <h4 className="m-0 text-sm font-semibold">Trigger</h4>
                <p className="m-0 text-sm text-secondary">
                    {message.is_code_send
                        ? 'Your code sends this email with one API call, using its template key.'
                        : (trigger?.label ?? 'No trigger set up yet')}
                </p>
            </div>
            {(message.code_email_id || message.template_id) && (
                <div className="flex flex-wrap gap-2">
                    {message.code_email_id && (
                        <LemonButton
                            type="secondary"
                            size="small"
                            to={urls.transactionalCodeEmail(message.code_email_id)}
                            data-attr="messaging-overview-peek-code-email"
                        >
                            Open the code email
                        </LemonButton>
                    )}
                    {message.template_id && (
                        <LemonButton
                            type="secondary"
                            size="small"
                            to={urls.transactionalTemplate(message.template_id)}
                            data-attr="messaging-overview-peek-template"
                        >
                            Open the template
                        </LemonButton>
                    )}
                </div>
            )}
            {!message.is_code_send && !message.template_id && (
                <p className="m-0 text-sm text-secondary">
                    This message is not sent from code. Open it in the editor to change its trigger.
                </p>
            )}
        </div>
    )
}
