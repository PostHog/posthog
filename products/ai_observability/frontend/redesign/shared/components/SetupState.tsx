import { ReactNode } from 'react'

import { LemonButton, LemonTag } from '@posthog/lemon-ui'

export type SetupStateAction = {
    label: string
    'data-attr': string
} & ({ to: string; targetBlank?: boolean; onClick?: never } | { onClick: () => void; to?: never; targetBlank?: never })

export interface SetupStateProps {
    title: string
    description: ReactNode
    /** Omitted when the state has no step to take, such as clusters that are on but have not run. */
    primaryAction?: SetupStateAction
    secondaryAction?: SetupStateAction
    /** Rows shaped like the surface's real ones, filled with invented data. */
    example: ReactNode
}

// The React 18 types have no `inert` prop, so the attribute goes in through a spread.
// React passes an unknown attribute with a string value to the DOM unchanged.
const INERT = { inert: '' }

function ActionButton({ action, type }: { action: SetupStateAction; type: 'primary' | 'tertiary' }): JSX.Element {
    return (
        <LemonButton
            type={type}
            size="small"
            to={action.to}
            targetBlank={action.targetBlank}
            onClick={action.onClick}
            data-attr={action['data-attr']}
        >
            {action.label}
        </LemonButton>
    )
}

export function SetupState({
    title,
    description,
    primaryAction,
    secondaryAction,
    example,
}: SetupStateProps): JSX.Element {
    return (
        <div className="flex flex-col gap-2">
            {/* The example and the card share one grid cell, so the section grows to whichever is taller. */}
            <div className="grid">
                <div
                    aria-hidden="true"
                    className="pointer-events-none col-start-1 row-start-1 min-h-40 select-none overflow-hidden opacity-40"
                    {...INERT}
                >
                    {example}
                </div>
                <div className="relative col-start-1 row-start-1 flex items-center justify-center p-2">
                    <div className="flex max-w-96 flex-col items-center gap-2 rounded border bg-surface-primary p-4 text-center">
                        <h4 className="m-0 text-base font-semibold">{title}</h4>
                        <div className="text-sm text-secondary">{description}</div>
                        {primaryAction || secondaryAction ? (
                            <div className="flex flex-wrap justify-center gap-2">
                                {primaryAction ? <ActionButton action={primaryAction} type="primary" /> : null}
                                {secondaryAction ? <ActionButton action={secondaryAction} type="tertiary" /> : null}
                            </div>
                        ) : null}
                    </div>
                </div>
            </div>
            <div className="flex justify-end">
                <LemonTag type="muted" size="small">
                    Example data
                </LemonTag>
            </div>
        </div>
    )
}
