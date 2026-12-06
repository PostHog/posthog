// PROTOTYPE (throwaway): the row's leading icon carries both the kind and the attention state, replacing the
// stacked kind, channel, status and "Needs attention" pills with one glowing icon and a tooltip.
import clsx from 'clsx'

import { IconBolt, IconCode, IconDecisionTree, IconMegaphone } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'

import type { MessagingOverviewKindEnumApi } from 'products/workflows/frontend/generated/api.schemas'

import { KIND_LABELS } from '../messagingMetrics'

const KIND_STYLE: Record<MessagingOverviewKindEnumApi | 'code', string> = {
    workflow: 'bg-[color-mix(in_oklab,var(--color-blue-500)_14%,transparent)] text-[var(--color-blue-500)]',
    broadcast: 'bg-[color-mix(in_oklab,var(--color-violet-500)_14%,transparent)] text-[var(--color-violet-500)]',
    transactional: 'bg-[color-mix(in_oklab,var(--color-teal-500)_16%,transparent)] text-[var(--color-teal-600)]',
    code: 'bg-[color-mix(in_oklab,var(--color-teal-500)_16%,transparent)] text-[var(--color-teal-600)]',
}

export function PrototypeKindIcon({
    kind,
    isCodeSend = false,
    tone = null,
    reason,
}: {
    kind: MessagingOverviewKindEnumApi
    isCodeSend?: boolean
    tone?: 'warning' | 'danger' | null
    reason?: string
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
    const label = isCodeSend ? 'Transactional · sent from code' : KIND_LABELS[kind]
    return (
        <Tooltip
            title={
                tone ? (
                    <div className="flex flex-col gap-0.5">
                        <span className="font-semibold">{tone === 'danger' ? 'Failed' : 'Needs attention'}</span>
                        <span>{reason || 'Check this message.'}</span>
                        <span className="opacity-70">{label}</span>
                    </div>
                ) : (
                    label
                )
            }
        >
            <span
                className={clsx(
                    'relative flex size-8 shrink-0 items-center justify-center rounded-md text-base',
                    KIND_STYLE[isCodeSend ? 'code' : kind],
                    tone === 'warning' &&
                        'ring-2 ring-[var(--warning)] shadow-[0_0_0_4px_color-mix(in_oklab,var(--warning)_25%,transparent),0_0_12px_color-mix(in_oklab,var(--warning)_45%,transparent)]',
                    tone === 'danger' &&
                        'ring-2 ring-[var(--danger)] shadow-[0_0_0_4px_color-mix(in_oklab,var(--danger)_22%,transparent),0_0_12px_color-mix(in_oklab,var(--danger)_45%,transparent)]'
                )}
                data-attr="prototype-kind-icon"
                data-tone={tone ?? 'none'}
                tabIndex={0}
            >
                {icon}
                {tone && (
                    <span
                        className={clsx(
                            'absolute -right-1 -top-1 size-2.5 rounded-full border-2 border-[var(--color-bg-surface-primary)]',
                            tone === 'danger' ? 'bg-[var(--danger)]' : 'bg-[var(--warning)]'
                        )}
                    />
                )}
            </span>
        </Tooltip>
    )
}
