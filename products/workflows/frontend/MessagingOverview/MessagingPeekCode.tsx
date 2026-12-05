import { useValues } from 'kea'

import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { isUUIDLike } from 'lib/utils/guards'
import { urls } from 'scenes/urls'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { workflowTrigger } from './messagingMetrics'
import { messagingPeekLogic } from './messagingPeekLogic'

export function MessagingPeekCode({ message }: { message: MessagingMessageApi }): JSX.Element {
    const { workflow, workflowLoading } = useValues(messagingPeekLogic)
    const trigger = workflow ? workflowTrigger(workflow.trigger) : null
    const templateId = message.template_id && isUUIDLike(message.template_id) ? message.template_id : null
    const sentByCall = message.is_code_send || trigger?.type === 'api' || trigger?.type === 'webhook'

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-overview-peek-code">
            <div className="flex flex-col gap-1">
                <h4 className="m-0 text-sm font-semibold">Trigger</h4>
                {message.is_code_send ? (
                    <p className="m-0 text-sm text-secondary">
                        Your code sends this email with one API call, using its template key.
                    </p>
                ) : workflow ? (
                    <p className="m-0 text-sm text-secondary">{trigger?.label ?? 'No trigger set up yet'}</p>
                ) : workflowLoading ? (
                    <LemonSkeleton className="h-4 w-48" />
                ) : (
                    <p className="m-0 text-sm text-secondary">
                        Couldn't load the trigger. Open the message in the editor to see it.
                    </p>
                )}
            </div>
            {(message.code_email_id || templateId) && (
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
                    {templateId && (
                        <LemonButton
                            type="secondary"
                            size="small"
                            to={urls.transactionalTemplate(templateId)}
                            data-attr="messaging-overview-peek-template"
                        >
                            Open the template
                        </LemonButton>
                    )}
                </div>
            )}
            {workflow && !sentByCall && !templateId && (
                <p className="m-0 text-sm text-secondary">
                    This message is not sent from code. Open it in the editor to change its trigger.
                </p>
            )}
        </div>
    )
}
