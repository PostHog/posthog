import clsx from 'clsx'

import { IconBolt, IconCode, IconDecisionTree, IconMegaphone } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import type { MessagingOverviewKindEnumApi } from 'products/workflows/frontend/generated/api.schemas'

import { KIND_LABELS } from './messagingMetrics'

export type KindIconTone = 'warning' | 'danger' | null

const KIND_STYLE: Record<MessagingOverviewKindEnumApi | 'code', string> = {
    workflow: 'bg-[color-mix(in_oklab,var(--color-blue-500)_14%,transparent)] text-[var(--color-blue-500)]',
    broadcast: 'bg-[color-mix(in_oklab,var(--color-violet-500)_14%,transparent)] text-[var(--color-violet-500)]',
    transactional: 'bg-[color-mix(in_oklab,var(--color-teal-500)_16%,transparent)] text-[var(--color-teal-600)]',
    code: 'bg-[color-mix(in_oklab,var(--color-teal-500)_16%,transparent)] text-[var(--color-teal-600)]',
}

const TONE_STYLE: Record<Exclude<KindIconTone, null>, string> = {
    warning:
        'ring-2 ring-[var(--warning)] shadow-[0_0_0_3px_color-mix(in_oklab,var(--warning)_22%,transparent),0_0_10px_color-mix(in_oklab,var(--warning)_40%,transparent)]',
    danger: 'ring-2 ring-[var(--danger)] shadow-[0_0_0_3px_color-mix(in_oklab,var(--danger)_20%,transparent),0_0_10px_color-mix(in_oklab,var(--danger)_40%,transparent)]',
}

/** The kind of a message, with a glow when it needs attention, so a row needs no stack of status pills. */
export function MessagingKindIcon({
    kind,
    isCodeSend = false,
    tone = null,
    reason,
    size = 'medium',
}: {
    kind: MessagingOverviewKindEnumApi
    isCodeSend?: boolean
    tone?: KindIconTone
    reason?: string
    size?: 'small' | 'medium'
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
    const label = isCodeSend ? 'Transactional, sent from code' : KIND_LABELS[kind]
    return (
        <Tooltip
            title={
                tone ? (
                    <div className="flex flex-col gap-0.5">
                        <span className="font-semibold">{tone === 'danger' ? 'Failed' : 'Needs attention'}</span>
                        {reason && <span>{reason}</span>}
                        <span className="opacity-70">{label}</span>
                    </div>
                ) : (
                    label
                )
            }
        >
            <span
                className={clsx(
                    'relative flex shrink-0 items-center justify-center rounded-md',
                    size === 'small' ? 'size-6 text-sm' : 'size-8 text-base',
                    KIND_STYLE[isCodeSend ? 'code' : kind],
                    tone && TONE_STYLE[tone]
                )}
                data-attr="messaging-hub-kind-icon"
                data-tone={tone ?? 'none'}
            >
                {icon}
            </span>
        </Tooltip>
    )
}
