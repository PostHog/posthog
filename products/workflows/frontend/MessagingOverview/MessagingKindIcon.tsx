import { IconBolt, IconCode, IconDecisionTree, IconMegaphone } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import type { MessagingOverviewKindEnumApi } from 'products/workflows/frontend/generated/api.schemas'

import { KIND_LABELS } from './messagingMetrics'

export function MessagingKindIcon({
    kind,
    isCodeSend = false,
}: {
    kind: MessagingOverviewKindEnumApi
    isCodeSend?: boolean
}): JSX.Element {
    const icon = isCodeSend ? (
        <IconCode />
    ) : kind === 'broadcast' ? (
        <IconMegaphone />
    ) : kind === 'transactional' ? (
        <IconBolt />
    ) : (
        <IconDecisionTree />
    )
    return (
        <Tooltip title={isCodeSend ? 'Sent from code' : KIND_LABELS[kind]}>
            <span className="flex size-7 shrink-0 items-center justify-center rounded bg-surface-secondary text-base text-secondary">
                {icon}
            </span>
        </Tooltip>
    )
}
