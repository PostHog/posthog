import type { ComponentType } from 'react'

import { IconExternal } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

export interface FeedEmptyNoteAction {
    label: string
    to?: string
    onClick?: () => void
    targetBlank?: boolean
    loading?: boolean
    disabledReason?: string | null
    dataAttr: string
}

export interface FeedEmptyNoteProps {
    illustration: ComponentType<{ className?: string }>
    title: string
    body: string
    detail?: React.ReactNode
    /** The fix that clears the whole state. Left out when each scanner carries its own fix in the detail. */
    primary?: FeedEmptyNoteAction | null
    secondary?: FeedEmptyNoteAction | React.ReactNode | null
    'data-attr'?: string
}

function isAction(value: unknown): value is FeedEmptyNoteAction {
    return typeof value === 'object' && value !== null && 'label' in value && 'dataAttr' in value
}

function NoteButton({ action, type }: { action: FeedEmptyNoteAction; type: 'primary' | 'secondary' }): JSX.Element {
    return (
        <LemonButton
            type={type}
            to={action.to}
            onClick={action.onClick}
            targetBlank={action.targetBlank}
            loading={action.loading}
            disabledReason={action.disabledReason}
            sideIcon={action.targetBlank ? <IconExternal /> : undefined}
            data-attr={action.dataAttr}
        >
            {action.label}
        </LemonButton>
    )
}

/** The one shape every empty feed takes: illustration, heading, body, one detail block, then at most two buttons. */
export function FeedEmptyNote({
    illustration: Illustration,
    title,
    body,
    detail,
    primary,
    secondary,
    'data-attr': dataAttr,
}: FeedEmptyNoteProps): JSX.Element {
    return (
        <section
            className="flex min-h-[30rem] flex-col items-center justify-center gap-5 rounded-lg border bg-surface-primary px-8 py-10 text-center"
            data-attr={dataAttr}
        >
            <Illustration className="size-28 shrink-0" />
            <div className="flex max-w-lg flex-col gap-2">
                <h3 className="m-0 text-lg font-semibold">{title}</h3>
                <p className="m-0 text-secondary">{body}</p>
            </div>
            {detail && <div className="flex w-full max-w-md flex-col gap-2">{detail}</div>}
            {(primary || secondary) && (
                <div className="flex flex-wrap items-center justify-center gap-2">
                    {primary && <NoteButton action={primary} type="primary" />}
                    {isAction(secondary) ? <NoteButton action={secondary} type="secondary" /> : secondary}
                </div>
            )}
        </section>
    )
}
