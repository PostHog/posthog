import { LemonTableColumn, LemonTag, Tooltip } from '@posthog/lemon-ui'

import type { TransactionalEmailLogEntryApi } from 'products/messaging/frontend/generated/api.schemas'

import {
    EMAIL_STATUS_DESCRIPTION,
    EMAIL_STATUS_LABEL,
    EMAIL_STATUS_TAG,
    emailReasonText,
} from '../../../Transactional/log/emailLogStatus'
import { PeekLink } from '../../drawer/PeekLink'

type SendColumn = LemonTableColumn<TransactionalEmailLogEntryApi, keyof TransactionalEmailLogEntryApi | undefined>

export const SEND_RECIPIENT_COLUMN: SendColumn = {
    title: 'Recipient',
    key: 'recipient',
    render: (_, send) => (
        <PeekLink
            target={{ kind: 'send', id: send.message_id }}
            title={send.template_name || null}
            className="ph-no-capture block max-w-[20rem] truncate font-semibold text-primary hover:underline"
        >
            {send.recipient}
        </PeekLink>
    ),
}

export const SEND_MESSAGE_COLUMN: SendColumn = {
    title: 'Message',
    key: 'template',
    render: (_, send) => (
        <span className="ph-no-capture block max-w-[18rem] truncate" title={send.template_name}>
            {send.template_name || <span className="text-secondary">Deleted email</span>}
        </span>
    ),
}

export const SEND_STATUS_COLUMN: SendColumn = {
    title: 'Status',
    key: 'status',
    width: 0,
    render: (_, send) => (
        <Tooltip title={emailReasonText(send.reason) ?? EMAIL_STATUS_DESCRIPTION[send.status]}>
            <LemonTag type={EMAIL_STATUS_TAG[send.status]} className="whitespace-nowrap">
                {EMAIL_STATUS_LABEL[send.status]}
            </LemonTag>
        </Tooltip>
    ),
}
