import './SceneHeader.scss'

import { ReactNode, Ref } from 'react'

import { Text, cn } from '@posthog/quill'

export interface SceneHeaderProps {
    /** Where the scene sits: a `SceneHeaderTrail`. A name nobody can rename is its last crumb. */
    trail?: ReactNode
    /** The scene's editable name after the trail, or the tags that follow a static name. */
    name?: ReactNode
    /** The scene menu bar portals its menus in here, after the name. */
    menuSlotRef?: Ref<HTMLDivElement>
    /** Page actions, with the page's primary action last. Below 576px of scene only the last one stays. */
    actions?: ReactNode
    description?: ReactNode
    /** A callout about this object, between the header and its second row, so it shows on every tab. */
    pageCallout?: ReactNode
    tabs?: ReactNode
    /** Actions for the selected tab, after the tabs. They wrap under the tabs when the row runs out of room. */
    tabActions?: ReactNode
    /** One sentence under the header on what the selected tab shows, for a tab whose label does not say it. */
    tabDescription?: ReactNode
    className?: string
}

/**
 * The header every scene gets under the Today layout. The first row holds the trail, the name, the scene's menus and
 * its actions. An optional second line holds the page description, and an optional second row holds tabs and their
 * actions. The sidebar pane header beside it reads `data-lines` to match its height, so both bottom borders stay in
 * one line.
 *
 * As the scene narrows, the parts fold at fixed widths: crumbs drop to their icons below 896px, the menus fold into one
 * Menu button below 768px, and below 576px only the primary action stays.
 */
export function SceneHeader({
    trail,
    name,
    menuSlotRef,
    actions,
    description,
    pageCallout,
    tabs,
    tabActions,
    tabDescription,
    className,
}: SceneHeaderProps): JSX.Element {
    const secondRow = !!tabs || !!tabActions
    return (
        <>
            <header
                data-quill
                data-scene-header
                data-lines={description ? 2 : 1}
                className={cn(
                    'z-30 flex shrink-0 flex-col gap-0.5 border-b border-[var(--border)] bg-[var(--scene-layout-background)]',
                    '-top-[calc(var(--spacing)*4)] @2xl/main-content:sticky',
                    // The first line starts 7px down at either height, as in the sidebar pane header, so the buttons of
                    // both headers sit on one line.
                    'pt-1.75',
                    description ? 'pb-1.5' : 'h-10.5',
                    // The second row scrolls under a sticky header, so the header keeps its own divider. In a scene too
                    // narrow to stick, the header has one divider, under the second row.
                    secondRow && '@max-2xl/main-content:border-b-transparent',
                    className,
                    // Last, so a scene's own spacing cannot move the row. The sidebar toggle must sit on the same spot
                    // in every scene.
                    'px-4'
                )}
            >
                <div className="flex h-7 min-w-0 items-center gap-1">
                    {trail}
                    {name}
                    <div
                        ref={menuSlotRef}
                        data-scene-header-menus
                        className="ms-1 flex shrink-0 items-center empty:hidden"
                    />
                    {actions && (
                        <div data-scene-header-actions className="ms-auto flex shrink-0 items-center gap-1">
                            {actions}
                        </div>
                    )}
                </div>
                {/* 24px, so the description's editor opens in the line without moving anything below. */}
                {description && <div className="flex h-6 min-w-0 items-center">{description}</div>}
            </header>
            {pageCallout}
            {secondRow && (
                <div
                    data-quill
                    data-scene-header-row2
                    className="-mx-4 -mt-4 flex min-h-9.5 shrink-0 flex-wrap items-center gap-x-3 border-b border-[var(--border)] px-4"
                >
                    {tabs}
                    {tabActions && (
                        <div
                            data-scene-header-tab-actions
                            className="ms-auto flex flex-wrap items-center justify-end gap-1 py-1"
                        >
                            {tabActions}
                        </div>
                    )}
                </div>
            )}
            {tabDescription && (
                // The app's base styles give a paragraph a bottom margin, which would double the gap above the body.
                <Text data-quill size="sm" variant="muted" data-attr="scene-tab-descriptor" className="mb-0">
                    {tabDescription}
                </Text>
            )}
        </>
    )
}
