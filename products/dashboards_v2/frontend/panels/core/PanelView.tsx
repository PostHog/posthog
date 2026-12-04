import './PanelView.css'

import { type ComponentType, type ReactNode, Suspense, memo, useContext, useLayoutEffect } from 'react'

import { IconLineGraph, IconPuzzle, IconWarning, IconWrench } from '@posthog/icons'
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle, IconStack, IconStackItem, Skeleton } from '@posthog/quill'

import { ErrorBoundary, PANEL_ERROR_TAG } from './ErrorBoundary'
import type { PanelType } from './panelDefinition'
import { PanelHostContext } from './panelHostContext'
import { type SavedPanel } from './panelSchema'

export function PanelCrashed(): JSX.Element {
    return (
        <PanelMessage
            problem="error"
            title="This panel hit an error"
            description="Refresh the page, and if it keeps happening contact support."
        />
    )
}

/** Keeps the dashboard load open while code downloads. A fallback that suspends would otherwise let the load end without its panel. */
export function HoldsLoad(): null {
    const { timing } = useContext(PanelHostContext)
    useLayoutEffect(() => timing?.hold(), [timing])
    return null
}

/** Why a panel shows a message instead of its content. */
export type PanelProblem = 'error' | 'unknownType' | 'invalidSettings' | 'failedQuery' | 'empty'

function ProblemIcon({ icon, color }: { icon: JSX.Element; color: string }): JSX.Element {
    return (
        <IconStack>
            <IconStackItem color={color}>{icon}</IconStackItem>
        </IconStack>
    )
}

// Icons and colors match the quill states on v1 insights, so a tile reads the same on both dashboards.
const ILLUSTRATIONS: Record<PanelProblem, JSX.Element> = {
    error: <ProblemIcon icon={<IconWarning />} color="var(--destructive-foreground)" />,
    unknownType: <ProblemIcon icon={<IconPuzzle />} color="var(--warning-foreground)" />,
    invalidSettings: <ProblemIcon icon={<IconWrench />} color="var(--warning-foreground)" />,
    failedQuery: <ProblemIcon icon={<IconWarning />} color="var(--destructive-foreground)" />,
    empty: <ProblemIcon icon={<IconLineGraph />} color="var(--color-product-product-analytics-light)" />,
}

const LINE_WIDTHS = ['3-4', 'full', '5-6', '2-3']

/** Lines of text, which fit any panel better than one block, since the panel's shape is not known yet. */
export function PanelLoading(): JSX.Element {
    return (
        <div className="PanelLoading" aria-busy="true">
            {LINE_WIDTHS.map((width) => (
                <Skeleton key={width} className={`PanelLoading__line PanelLoading__line--${width}`} />
            ))}
        </div>
    )
}

/**
 * A title and an optional line of detail in place of a panel's content, such as when it is empty, fails or can't be
 * shown. A narrow tile gets smaller text and a smaller picture, and a short one drops the picture, so the title is
 * never cut off.
 */
export function PanelMessage({
    problem,
    title,
    description,
    illustration,
}: {
    problem?: PanelProblem
    title: string
    description?: string
    /** Replaces the problem's built-in illustration, such as a product's own hedgehog. */
    illustration?: ReactNode
}): JSX.Element {
    const shown = illustration ?? (problem && ILLUSTRATIONS[problem])
    return (
        <Empty className="PanelMessage">
            <EmptyHeader>
                {shown && <div className="PanelMessage__illustration">{shown}</div>}
                <EmptyTitle className="PanelMessage__title">{title}</EmptyTitle>
                {description && (
                    <EmptyDescription className="PanelMessage__description" title={description}>
                        {description}
                    </EmptyDescription>
                )}
            </EmptyHeader>
        </Empty>
    )
}

/**
 * Memoised on the panel, its definition and `setConfig`, which all keep their identity through every layout edit, so
 * moving tiles never re-renders it.
 */
export const PanelView = memo(function PanelView({
    panel,
    definition,
    setConfig,
}: {
    panel: SavedPanel
    definition: PanelType | undefined
    setConfig?: (config: unknown) => void
}): JSX.Element {
    if (!definition) {
        return (
            <PanelMessage
                problem="unknownType"
                title="This panel type isn't available"
                description="This dashboard can't show panels of this type."
            />
        )
    }
    if (definition.configError(panel.config)) {
        return (
            <PanelMessage
                problem="invalidSettings"
                title="This panel's settings aren't valid"
                description="Its saved settings don't match its panel type."
            />
        )
    }
    const Loading: ComponentType<{ panel: SavedPanel }> = definition.Loading ?? PanelLoading
    // One panel that throws or suspends shows its own state, and the rest of the dashboard keeps working.
    return (
        <ErrorBoundary resetKey={panel} tag={PANEL_ERROR_TAG} fallback={<PanelCrashed />}>
            <Suspense
                fallback={
                    <>
                        <HoldsLoad />
                        <Loading panel={panel} />
                    </>
                }
            >
                <definition.Component panel={panel} setConfig={setConfig} />
            </Suspense>
        </ErrorBoundary>
    )
})
