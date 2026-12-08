import './ContentTile.css'

import clsx from 'clsx'
import { type CSSProperties, useEffect, useMemo, useState } from 'react'

import { IconWarning } from '@posthog/icons'
import {
    Card,
    CardContent,
    CardDescription,
    CardFooter,
    CardHeader,
    CardTitle,
    Popover,
    PopoverContent,
    PopoverTrigger,
} from '@posthog/quill'

import { ActionContextMenu, hasMenuActions } from '../../menu/ActionContextMenu'
import type { MenuAction } from '../../menu/menuAction'
import { AppearanceScope } from '../../panels/core/appearance'
import { ErrorBoundary, PANEL_ERROR_TAG } from '../../panels/core/ErrorBoundary'
import { type PanelType, panelSlots } from '../../panels/core/panelDefinition'
import { type SavedPanel, shownDescription } from '../../panels/core/panelSchema'
import { type TileCustomization, findPanel } from '../../panels/core/panelSpec'
import { PanelView } from '../../panels/core/PanelView'
import { TileBackgroundContext } from '../../panels/core/tileBackground'
import { type TileWarning, TileWarningContext } from '../../panels/core/tileWarning'
import { DescriptionIcon } from './DescriptionIcon'
import { DescriptionMarkdown, descriptionText } from './DescriptionMarkdown'
import type { TileEditControl } from './EditTileButton'
import { TileActions } from './TileActions'
import { showsBorder, tileBackgroundColor, tileBackgroundStyle } from './tileAppearance'
import { DESCRIPTION_IMAGE_ONLY_CLASS, INTERACTIVE_ONLY_CLASS, hasPart, isPartShown, showsPart } from './tileParts'

const NO_ACTIONS: MenuAction[] = []

function cardLook(
    panel: SavedPanel,
    customizations: TileCustomization[],
    fromPanel: string | null
): { className: string; style: CSSProperties | undefined } {
    const color = fromPanel ?? tileBackgroundColor(panel, customizations)
    return {
        className: clsx(!showsBorder(panel) && 'dash-ContentTile--no-border'),
        style: tileBackgroundStyle(color),
    }
}

function heightAnimates(): boolean {
    return (
        typeof CSS !== 'undefined' &&
        CSS.supports?.('interpolate-size', 'allow-keywords') === true &&
        !window.matchMedia('(prefers-reduced-motion: reduce)').matches
    )
}

/**
 * One panel in its card: header, body and footer. It reads no dashboard, so a page can render a single panel on
 * its own. Inside a dashboard, `DashboardContentTile` passes both kinds of actions.
 */
// A popover rather than a tooltip, so each problem gets its own line and the text can be selected and copied.
function WarningIcon({ warning }: { warning: TileWarning }): JSX.Element {
    return (
        <Popover>
            <PopoverTrigger
                openOnHover
                render={<button type="button" className="dash-ContentTile__warning-icon" aria-label={warning.title} />}
            >
                <IconWarning />
            </PopoverTrigger>
            <PopoverContent align="start" className="dash-ContentTile__warning gap-2">
                <span className="dash-ContentTile__warning-title">{warning.title}</span>
                <ul className="dash-ContentTile__warning-list">
                    {warning.items.map(({ label, detail }) => (
                        <li key={label}>
                            <span className="dash-ContentTile__warning-title">{label}</span>
                            <span className="dash-ContentTile__warning-detail">{`: ${detail}`}</span>
                        </li>
                    ))}
                </ul>
            </PopoverContent>
        </Popover>
    )
}

export function ContentTile({
    panel,
    panels,
    actions = NO_ACTIONS,
    placementActions = NO_ACTIONS,
    editable = false,
    editControl,
    setConfig,
}: {
    panel: SavedPanel
    /** The panel types the page can show. The card renders the one that `panel.type` names. */
    panels: PanelType[]
    /** What a person can do to the tile itself, such as change its chart type. Shown on right-click. */
    actions?: MenuAction[]
    /** What a person can do to where the tile sits, such as move or remove it. Left out on a tile outside a dashboard. */
    placementActions?: MenuAction[]
    editable?: boolean
    /** Adds an Edit button beside the menu button. Left out on a tile whose panel type has no editor. */
    editControl?: TileEditControl
    /** Lets a panel that edits in place, such as text, save its config. Left out, the panel is read-only. */
    setConfig?: (config: unknown) => void
}): JSX.Element {
    const definition = findPanel(panels, panel.type)
    const slots = panelSlots(definition)
    const hasHeader = hasPart(panel, 'header', slots)
    const showHeader = hasHeader && showsPart(panel, 'header')
    // A hidden header unmounts once its animation ends, so a dashboard of headerless tiles carries no header markup.
    const [headerMounted, setHeaderMounted] = useState(showHeader)
    const [headerEntering, setHeaderEntering] = useState(false)
    if (showHeader && !headerMounted) {
        setHeaderMounted(true)
        setHeaderEntering(true)
    }
    // Without a height transition no transitionend fires, so the header unmounts straight away.
    useEffect(() => {
        if (!showHeader && headerMounted && !heightAnimates()) {
            setHeaderMounted(false)
            setHeaderEntering(false)
        }
    }, [showHeader, headerMounted])
    const showFooter = isPartShown(panel, 'footer', slots)
    const [backgroundFromPanel, setBackgroundFromPanel] = useState<string | null>(null)
    const [warning, setWarning] = useState<TileWarning | null>(null)
    const look = cardLook(panel, definition?.allowedCustomizations ?? [], backgroundFromPanel)
    const { mode: descriptionMode, text: description } = shownDescription(panel)
    const HeaderExtra = definition?.HeaderExtra
    const Footer = definition?.Footer
    // Placement goes first so the slideshow stays above the image download in the shared view group.
    const menu = useMemo(() => [...placementActions, ...actions], [actions, placementActions])
    const hasMenu = hasMenuActions(menu)
    const hasActions = hasMenu || !!editControl

    return (
        <ActionContextMenu actions={menu}>
            <AppearanceScope themeId={panel.appearance?.colorTheme}>
                <Card
                    size="sm"
                    // A tile without a header has no title bar, so the whole tile is what it is dragged by.
                    className={clsx(
                        'dash-ContentTile',
                        look.className,
                        editable && !showHeader && 'TileGrid__handle',
                        definition?.showOnInteractiveOnly(panel) && INTERACTIVE_ONLY_CLASS
                    )}
                    style={look.style}
                >
                    {hasHeader && (showHeader || headerMounted) && (
                        <CardHeader
                            className={clsx(
                                editable && showHeader && 'TileGrid__handle',
                                headerEntering && 'dash-ContentTile__header--entering',
                                !showHeader && 'dash-ContentTile__header--hidden'
                            )}
                            onTransitionEnd={(event) => {
                                if (
                                    !showHeader &&
                                    event.target === event.currentTarget &&
                                    event.propertyName === 'height'
                                ) {
                                    setHeaderMounted(false)
                                    setHeaderEntering(false)
                                }
                            }}
                        >
                            <CardTitle className="dash-ContentTile__title">
                                <span className="dash-ContentTile__title-text TileGrid__text">{panel.title}</span>
                                {description && descriptionMode === 'icon' && (
                                    <DescriptionIcon description={description} />
                                )}
                                {warning && <WarningIcon warning={warning} />}
                            </CardTitle>
                            {description && (
                                <CardDescription
                                    className={clsx(
                                        'dash-ContentTile__description TileGrid__text',
                                        descriptionMode === 'icon' && DESCRIPTION_IMAGE_ONLY_CLASS
                                    )}
                                    title={descriptionText(description)}
                                >
                                    <DescriptionMarkdown text={description} />
                                </CardDescription>
                            )}
                            {(HeaderExtra || hasActions) && (
                                <TileActions menu={hasMenu} editControl={editControl}>
                                    {HeaderExtra && (
                                        <ErrorBoundary resetKey={panel} tag={PANEL_ERROR_TAG} fallback={null}>
                                            <HeaderExtra panel={panel} />
                                        </ErrorBoundary>
                                    )}
                                </TileActions>
                            )}
                        </CardHeader>
                    )}
                    {!showHeader && hasActions && (
                        <TileActions
                            menu={hasMenu}
                            editControl={editControl}
                            className="dash-ContentTile__float-toolbar"
                        />
                    )}
                    <CardContent className="dash-ContentTile__body">
                        <TileBackgroundContext.Provider value={setBackgroundFromPanel}>
                            {/* A tile without a title bar has nowhere to put the icon, so its panel shows the warning. */}
                            <TileWarningContext.Provider value={showHeader ? setWarning : null}>
                                <PanelView panel={panel} definition={definition} setConfig={setConfig} />
                            </TileWarningContext.Provider>
                        </TileBackgroundContext.Provider>
                    </CardContent>
                    {showFooter && (
                        // The grid's drag cancel selector lists this class, so a tile dragged by its body never starts a drag here.
                        <CardFooter className="dash-ContentTile__footer">
                            {Footer && (
                                <ErrorBoundary resetKey={panel} tag={PANEL_ERROR_TAG} fallback={null}>
                                    <Footer panel={panel} />
                                </ErrorBoundary>
                            )}
                        </CardFooter>
                    )}
                </Card>
            </AppearanceScope>
        </ActionContextMenu>
    )
}
