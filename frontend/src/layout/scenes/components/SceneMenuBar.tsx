import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'
import {
    Children,
    ComponentProps,
    ReactNode,
    createContext,
    isValidElement,
    useContext,
    useEffect,
    useMemo,
    useState,
} from 'react'
import { createPortal } from 'react-dom'

import { IconExternal, IconGear, IconList, IconSidePanel, IconSparkles } from '@posthog/icons'
import {
    Badge,
    Button,
    DropdownMenuFilterProvider,
    Menubar,
    MenubarCheckboxItem,
    MenubarContent,
    MenubarGroup,
    MenubarItem,
    MenubarLabel,
    MenubarMenu,
    MenubarRadioGroup,
    MenubarRadioItem,
    MenubarSeparator,
    MenubarShortcut,
    MenubarSub,
    MenubarSubContent,
    MenubarSubTrigger,
    MenubarTrigger,
    Popover,
    PopoverContent,
    PopoverTrigger,
} from '@posthog/quill'

import { SetupReminderContext } from 'lib/components/ProductEmptyState/setupReminderContext'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { IconBlank } from 'lib/lemon-ui/icons'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { cn } from 'lib/utils/css-classes'
import { sceneLogic } from 'scenes/sceneLogic'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { sceneLayoutLogic } from '~/layout/scenes/sceneLayoutLogic'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { SidePanelTab } from '~/types'

import { SceneContentContext } from './SceneContent'
import {
    SceneMenuBarFoldContext,
    SceneMenuBarIndexContext,
    SceneMenuBarIndexEntry,
    SceneMenuBarSearchContext,
    SceneMenuBarSearchPanel,
    textOf,
    useSceneMenuBarIndexCount,
} from './SceneMenuBarSearch'
import { useFillSceneMenuBarSlot, useSceneMenuBarSlot } from './SceneMenuBarSlotProvider'
import { getSceneSettingsUrl } from './sceneSettingsUrl'

/**
 * Central instrumentation for the SceneMenuBar experiment (`SCENE_MENU_BAR` flag). Capturing
 * here means every scene that adopts the bar reports engagement without per-scene wiring.
 * Scene id is read off `sceneLogic` without subscribing so capture never triggers a re-render.
 */
function captureSceneMenuBar(event: string, properties: Record<string, unknown> = {}): void {
    posthog.capture(event, {
        scene: sceneLogic.findMounted()?.values.activeSceneId ?? null,
        ...properties,
    })
}

/**
 * Scene layouts where the surrounding container applies horizontal/vertical padding to
 * scene content. In those layouts the menu bar uses negative margins to span edge-to-edge.
 * For unpadded layouts (app-raw, plain, etc.) the negatives would overshoot — we skip them.
 */
const PADDED_LAYOUTS = new Set(['app', 'app-container', 'app-full-scene-height'])

type SceneMenuBarProps = {
    children?: ReactNode
    className?: string
}

export function SceneMenuBar({ children, className }: SceneMenuBarProps): JSX.Element {
    const { sceneLayoutConfig } = useValues(sceneLayoutLogic)
    const layout = sceneLayoutConfig?.layout ?? 'app'
    const isPaddedLayout = PADDED_LAYOUTS.has(layout)
    const { todayRailEnabled } = useValues(todayShellLogic)
    const titleSlot = useSceneMenuBarSlot()
    // Under the Today layout the menus sit in the title row after the scene name. A scene without a title keeps the bar.
    const slot = todayRailEnabled ? titleSlot : null
    useFillSceneMenuBarSlot(!!slot)

    // A skipped product empty state parks its "isn't receiving data yet" reminder here so it
    // sits just below the bar. Null for every other scene, so nothing extra renders.
    const setupReminder = useContext(SetupReminderContext)

    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const searchable = !!todayRailNav
    const [barElement, setBarElement] = useState<HTMLDivElement | null>(null)
    // Help comes with every bar, so a page whose own menus are all empty shows no bar at all.
    const indexedItems = useSceneMenuBarIndexCount(searchable ? barElement : null)
    const helpItems = useSceneMenuBarIndexCount(searchable ? barElement : null, 'Help')
    const pageMenusEmpty = indexedItems !== null && indexedItems - (helpItems ?? 0) === 0
    const [menuOpened, setMenuOpened] = useState(false)
    const searchContext = useMemo(
        () => ({ root: barElement, inTitleRow: !!slot, menuOpened, onMenuOpen: () => setMenuOpened(true) }),
        [barElement, slot, menuOpened]
    )

    useEffect(() => {
        captureSceneMenuBar('scene menu bar shown')
    }, [])

    const bar = (
        <div
            ref={searchable ? setBarElement : undefined}
            data-attr="scene-menu-bar"
            data-scene-layout={layout}
            className={cn(
                'scene-menu-bar flex items-center',
                // The title slot places the menus itself. This chrome and these offsets only fit the bar at the scene top.
                !slot && [
                    'px-0.5 py-0.5 border-b border-primary justify-between',
                    // Below `lg` the navigation toggle floats over the top-left corner of the scene.
                    'max-lg:pl-10',
                    // Bleed past the scene container's padding so the bar feels full-width — only
                    // safe when the layout actually has padding to cancel. Unpadded layouts
                    // (app-raw, plain, etc.) would overflow.
                    isPaddedLayout && '-mx-4 -mt-4',
                    // When LemonTabs is the immediately preceding sibling it already bleeds with
                    // its own -mt-6, leaving the menu bar floating in the flex `gap-y-*`. Pull the
                    // bar up so they sit flush.
                    '[.LemonTabs+&]:-mt-6',
                ],
                className
            )}
        >
            {/*
                  Right-side cluster lives OUTSIDE <Menubar> so it doesn't pollute the Menubar's
                  CompositeRoot — that's what coordinates ArrowLeft/Right navigation and
                  hover-to-switch between menus.
                */}
            {searchable ? (
                <SceneMenuBarSearchContext.Provider value={searchContext}>
                    {/* Hidden rather than unmounted: the menus' item indexes stay mounted, so the bar returns when items do. */}
                    <Menubar className={cn('gap-0 border-0', pageMenusEmpty && 'hidden')}>
                        <SceneMenuBarSearchableMenus>{children}</SceneMenuBarSearchableMenus>
                    </Menubar>
                </SceneMenuBarSearchContext.Provider>
            ) : (
                <Menubar className="gap-0 border-0">
                    {children}
                    {todayRailEnabled && <SceneMenuBarHelpMenu />}
                </Menubar>
            )}

            {!slot && (
                <Badge className={cn('hidden @[800px]:flex', todayRailEnabled && 'me-1')}>OS-like menu (alpha)</Badge>
            )}
            {!todayRailEnabled && <SceneMenuBarRightLinks />}
        </div>
    )

    return (
        <>
            {slot ? createPortal(bar, slot) : bar}
            {setupReminder}
        </>
    )
}

const SEARCHABLE_MENU_ORDER: SceneMenuBarLabel[] = ['File', 'Edit', 'View', 'Metadata']

function menuRank(child: ReactNode): number {
    const label = isValidElement<{ label?: unknown }>(child) ? child.props.label : undefined
    const rank = typeof label === 'string' ? SEARCHABLE_MENU_ORDER.indexOf(label) : -1
    return rank === -1 ? SEARCHABLE_MENU_ORDER.length : rank
}

/**
 * The two-row header's menu set: File, Edit, View, Metadata, then Help, with "Staff only" folded into
 * the end of Help. In the scene header's title row the menus fold into one "Menu" when the header says the row ran out
 * of room. Outside it they fold below 1024px of main column.
 */
function SceneMenuBarSearchableMenus({ children }: { children: ReactNode }): JSX.Element {
    const menus: ReactNode[] = []
    const staffItems: ReactNode[] = []
    Children.toArray(children).forEach((child) => {
        if (
            isValidElement<SceneMenuBarMenuProps>(child) &&
            child.type === SceneMenuBarMenu &&
            child.props.label === 'Staff only'
        ) {
            staffItems.push(child.props.children)
        } else {
            menus.push(child)
        }
    })
    menus.sort((a, b) => menuRank(a) - menuRank(b))
    const help = <SceneMenuBarHelpMenu staffItems={staffItems} />

    return (
        <>
            <SceneMenuBarFoldMenu>
                {menus}
                {help}
            </SceneMenuBarFoldMenu>
            {menus}
            {help}
        </>
    )
}

function SceneMenuBarFoldMenu({ children }: { children: ReactNode }): JSX.Element {
    const [query, setQuery] = useState('')
    const search = useContext(SceneMenuBarSearchContext)
    const inTitleRow = !!search?.inTitleRow
    return (
        <DropdownMenuFilterProvider filter={null} value={query} onValueChange={setQuery} autoHighlight>
            <MenubarMenu
                onOpenChange={(open: boolean) => {
                    if (open) {
                        search?.onMenuOpen?.()
                        captureSceneMenuBar('scene menu bar menu opened', { menu: 'Menu' })
                    }
                }}
            >
                <MenubarTrigger
                    data-attr="scene-menu-bar-folded"
                    className={cn(
                        MENU_TRIGGER_CLASSES,
                        'cursor-pointer gap-1.5',
                        inTitleRow ? 'hidden @max-3xl/main-content:flex' : 'hidden @max-5xl/main-content:flex'
                    )}
                >
                    <IconList className="size-3.5" aria-hidden />
                    {/* A narrow scene keeps the icon. The word stays for screen readers. */}
                    <span className="@max-xl/main-content:sr-only">Menu</span>
                </MenubarTrigger>
                <MenubarContent flush align="start" className={SEARCHABLE_CONTENT_CLASSES}>
                    <SceneMenuBarFoldContext.Provider value={true}>
                        <SceneMenuBarSearchPanel menu={null} query={query}>
                            {children}
                        </SceneMenuBarSearchPanel>
                    </SceneMenuBarFoldContext.Provider>
                </MenubarContent>
            </MenubarMenu>
        </DropdownMenuFilterProvider>
    )
}

/** The last menu, as in macOS. Every scene gets it, so scenes never add their own. */
function SceneMenuBarHelpMenu({ staffItems = [] }: { staffItems?: ReactNode[] }): JSX.Element {
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const { productKey } = useContext(SceneContentContext)
    const settingsUrl = getSceneSettingsUrl(productKey)

    return (
        <SceneMenuBarMenu label="Help" dataAttr="scene-menu-bar-help">
            {settingsUrl && (
                <>
                    <SceneMenuBarItem
                        data-attr="scene-menu-bar-settings"
                        onClick={() => router.actions.push(settingsUrl)}
                    >
                        <IconGear />
                        Settings
                    </SceneMenuBarItem>
                    <SceneMenuBarSeparator />
                </>
            )}
            <SceneMenuBarItem
                data-attr="scene-menu-bar-docs"
                onClick={() => window.open('https://posthog.com/docs', '_blank', 'noopener')}
            >
                <IconExternal />
                Docs
            </SceneMenuBarItem>
            <SceneMenuBarItem
                data-attr="scene-menu-bar-support"
                opensFloatingUi
                onClick={() => openSidePanel(SidePanelTab.Support)}
            >
                <IconSidePanel />
                Support
            </SceneMenuBarItem>
            {staffItems.length > 0 && (
                <>
                    <SceneMenuBarSeparator />
                    <SceneMenuBarSection label="Staff only">{staffItems}</SceneMenuBarSection>
                </>
            )}
        </SceneMenuBarMenu>
    )
}

/** A labelled group inside a menu. Search shows its label in the item's path. */
function SceneMenuBarSection({ label, children }: { label: string; children: ReactNode }): JSX.Element {
    const scope = useContext(SceneMenuBarIndexContext)
    const sectionScope = useMemo(() => scope && { ...scope, path: [...scope.path, label] }, [scope, label])
    if (sectionScope) {
        return <SceneMenuBarIndexContext.Provider value={sectionScope}>{children}</SceneMenuBarIndexContext.Provider>
    }
    return (
        <MenubarGroup>
            <MenubarLabel>{label}</MenubarLabel>
            {children}
        </MenubarGroup>
    )
}

const RIGHT_TRIGGER_CLASSES = 'px-2 h-7 rounded-sm text-xs font-medium inline-flex items-center gap-1 text-foreground'
// The right links drop to icons in a narrow scene so the bar never pushes the scene sideways.
const RIGHT_TRIGGER_LABEL_CLASSES = 'hidden @min-[36rem]/main-content:inline'

function SceneMenuBarRightLinks(): JSX.Element {
    const { openSidePanel } = useActions(sidePanelStateLogic)
    const { productKey } = useContext(SceneContentContext)
    const settingsUrl = getSceneSettingsUrl(productKey)

    return (
        <div className="flex items-center gap-px pr-1">
            {settingsUrl && (
                <Button
                    data-attr="scene-menu-bar-settings"
                    aria-label="Settings"
                    className={RIGHT_TRIGGER_CLASSES}
                    onClick={() => captureSceneMenuBar('scene menu bar right link clicked', { link: 'settings' })}
                    render={<LinkPrimitive to={settingsUrl} />}
                >
                    <span className={RIGHT_TRIGGER_LABEL_CLASSES}>Settings</span>
                    <IconGear />
                </Button>
            )}
            <Button
                data-attr="scene-menu-bar-docs"
                aria-label="Docs"
                className={RIGHT_TRIGGER_CLASSES}
                onClick={() => captureSceneMenuBar('scene menu bar right link clicked', { link: 'docs' })}
                render={<LinkPrimitive to="https://posthog.com/docs" target="_blank" />}
            >
                <span className={RIGHT_TRIGGER_LABEL_CLASSES}>Docs</span>
                <IconExternal />
            </Button>
            <Button
                type="button"
                onClick={() => {
                    captureSceneMenuBar('scene menu bar right link clicked', { link: 'support' })
                    openSidePanel(SidePanelTab.Support)
                }}
                data-attr="scene-menu-bar-support"
                aria-label="Support"
                className={RIGHT_TRIGGER_CLASSES}
            >
                <span className={RIGHT_TRIGGER_LABEL_CLASSES}>Support</span>
                <IconSidePanel />
            </Button>
            <Button
                type="button"
                onClick={() => {
                    captureSceneMenuBar('scene menu bar right link clicked', { link: 'ai' })
                    openSidePanel(SidePanelTab.Max)
                }}
                data-attr="scene-menu-bar-ai"
                aria-label="PostHog AI"
                className={RIGHT_TRIGGER_CLASSES}
                variant="outline"
            >
                <IconSparkles className="text-ai group-hover/button-primitive:animate-hue-rotate" />
                <span className={RIGHT_TRIGGER_LABEL_CLASSES}>PostHog AI</span>
            </Button>
        </div>
    )
}

/**
 * Canonical menu set for SceneMenuBar. Use these labels in this order so the bar feels
 * consistent across PostHog scenes. Render only the menus your scene actually needs.
 *
 * Order: File → Edit → View → Metadata → Staff only (→ Help, added by the bar itself under the Today layout)
 *
 * - **File** — `<SceneMenuBarSubMenu label="Create">` at the top, then file/project ops,
 *   Export sub-menu, ──, **Delete / Archive / Restore** (destructive, at the bottom).
 * - **Edit** — Duplicate, Rename, scene-specific edits, state mutations
 *   (Pause/Resume, Activate/Deactivate), ──, grouped toggles
 *   (Pin/Fullscreen/Favorite/etc) using `<SceneMenuBarCheckboxItem>`.
 * - **View** *(conditional)* — Cross-resource viewing actions: View recordings,
 *   View metalytics, View related X. Anything that navigates the user to *see* something
 *   tangentially related to the current resource. Skip when there's nothing to view.
 * - **Metadata** *(use `SceneMenuBarPopover`)* — Tags, Evaluation contexts, Stage,
 *   Activity indicator, ExternalReferences.
 * - **Staff only** *(conditional)* — Debug panels, internal toggles.
 *
 * Right cluster includes PostHog AI, Docs, Support, and Settings when configured for the scene's product. Under the
 * Today layout Docs and Support move to the Help menu and Settings moves to the scene title row.
 *
 * Full conventions: `.agents/skills/scene-menu-bar/SKILL.md`.
 */
export type SceneMenuBarLabel = 'File' | 'Edit' | 'View' | 'Metadata' | 'Staff only' | (string & {})

type SceneMenuBarMenuProps = {
    /** Top-level menu label. Use canonical labels (File / Edit / View / Metadata / Staff only). */
    label: SceneMenuBarLabel
    children: ReactNode
    /** data-attr applied to the trigger for tests */
    dataAttr?: string
    /** Optional content alignment */
    align?: 'start' | 'center' | 'end'
    /** Class applied to the dropdown content — useful for widening menus that hold rich widgets */
    contentClassName?: string
    /**
     * Force the trigger into a disabled state regardless of children. Use when the menu's
     * items are guaranteed to be empty in a known state (e.g. unsaved resource) and you
     * still want the label visible. For purely empty children the trigger auto-disables.
     */
    disabled?: boolean
}

/**
 * True when no direct child of the menu would render anything visible. Catches
 * `{false && <Item/>}` / `{null}` / empty fragments. Components that return null at
 * render (e.g. SceneMenuBarFileItems with no tree entry) cannot be detected from the
 * parent — gate those at the caller or pass `disabled` explicitly.
 */
function hasNoRenderableChildren(children: ReactNode): boolean {
    return Children.toArray(children).length === 0
}

const MENU_TRIGGER_CLASSES =
    'flex items-center whitespace-nowrap outline-hidden select-none px-2 h-7 rounded-sm text-xs font-medium hover:bg-fill-hover data-[popup-open]:bg-fill-selected disabled:opacity-50 disabled:cursor-not-allowed disabled:hover:bg-transparent'

// Items that render nothing can leave a separator at an edge or two in a row. Hide those.
const STRAY_SEPARATOR_CLASSES =
    '[&_[role=separator]:is(:first-child,:last-child)]:hidden [&_[role=separator]+[role=separator]]:hidden'

const SEARCHABLE_CONTENT_CLASSES = cn(
    'w-max min-w-64',
    // A flush menu caps its list height for long filter lists. Scene menus are short, so let them use the screen.
    '*:max-h-(--available-height)',
    STRAY_SEPARATOR_CLASSES
)

export function SceneMenuBarMenu(props: SceneMenuBarMenuProps): JSX.Element | null {
    const search = useContext(SceneMenuBarSearchContext)
    const folded = useContext(SceneMenuBarFoldContext)
    if (search) {
        return folded ? <SceneMenuBarFoldedMenuGroup {...props} /> : <SceneMenuBarSearchableMenu {...props} />
    }
    return <SceneMenuBarPlainMenu {...props} />
}

function SceneMenuBarSearchableMenu({
    label,
    children,
    dataAttr,
    align = 'start',
    contentClassName,
    disabled,
}: SceneMenuBarMenuProps): JSX.Element {
    const [index, setIndex] = useState<HTMLDivElement | null>(null)
    const itemCount = useSceneMenuBarIndexCount(index)
    const [query, setQuery] = useState('')
    const indexable = !disabled && !hasNoRenderableChildren(children)
    const search = useContext(SceneMenuBarSearchContext)
    const inTitleRow = !!search?.inTitleRow
    const indexScope = useMemo(() => ({ menu: label, path: [] }), [label])

    return (
        <>
            {indexable && (
                <div hidden ref={setIndex}>
                    <SceneMenuBarIndexContext.Provider value={indexScope}>{children}</SceneMenuBarIndexContext.Provider>
                </div>
            )}
            {indexable && !!itemCount && (
                <DropdownMenuFilterProvider filter={null} value={query} onValueChange={setQuery} autoHighlight>
                    <MenubarMenu
                        onOpenChange={(open: boolean) => {
                            if (open) {
                                search?.onMenuOpen?.()
                                captureSceneMenuBar('scene menu bar menu opened', { menu: label })
                            }
                        }}
                    >
                        <MenubarTrigger
                            data-attr={dataAttr}
                            className={cn(
                                MENU_TRIGGER_CLASSES,
                                'cursor-pointer',
                                inTitleRow ? '@max-3xl/main-content:hidden' : '@max-5xl/main-content:hidden'
                            )}
                        >
                            {label}
                        </MenubarTrigger>
                        <MenubarContent
                            flush
                            align={align}
                            className={cn(SEARCHABLE_CONTENT_CLASSES, contentClassName)}
                        >
                            <SceneMenuBarSearchPanel menu={label} query={query}>
                                {children}
                            </SceneMenuBarSearchPanel>
                        </MenubarContent>
                    </MenubarMenu>
                </DropdownMenuFilterProvider>
            )}
        </>
    )
}

/** One menu as a labelled group inside the folded "Menu". Hidden when the menu's own index is empty. */
function SceneMenuBarFoldedMenuGroup({ label, children, disabled }: SceneMenuBarMenuProps): JSX.Element | null {
    const search = useContext(SceneMenuBarSearchContext)
    const itemCount = useSceneMenuBarIndexCount(search?.root ?? null, label)
    if (disabled || hasNoRenderableChildren(children) || !itemCount) {
        return null
    }
    return (
        <>
            <SceneMenuBarSeparator />
            <MenubarGroup>
                <MenubarLabel>{label}</MenubarLabel>
                {children}
            </MenubarGroup>
        </>
    )
}

function SceneMenuBarPlainMenu({
    label,
    children,
    dataAttr,
    align = 'start',
    contentClassName,
    disabled,
}: SceneMenuBarMenuProps): JSX.Element {
    const isDisabled = disabled || hasNoRenderableChildren(children)
    return (
        <MenubarMenu
            onOpenChange={(open: boolean) => {
                if (open) {
                    captureSceneMenuBar('scene menu bar menu opened', { menu: label })
                }
            }}
        >
            <MenubarTrigger data-attr={dataAttr} disabled={isDisabled} className={MENU_TRIGGER_CLASSES}>
                {label}
            </MenubarTrigger>
            <MenubarContent
                align={align}
                className={cn(
                    // Override DropdownMenuContent's default `w-(--anchor-width)` so menus size to content.
                    'w-auto min-w-max',
                    // Items that render nothing can leave a separator at an edge or two in a row. Hide those.
                    '[&_[role=separator]:is(:first-child,:last-child)]:hidden [&_[role=separator]+[role=separator]]:hidden',
                    contentClassName
                )}
            >
                {children}
            </MenubarContent>
        </MenubarMenu>
    )
}

// Item handlers take no event. Search runs them from a hidden button, which has no menu event to give them.
type SceneMenuBarItemProps = Omit<ComponentProps<typeof MenubarItem>, 'onClick'> & {
    onClick?: () => void
    /**
     * Append a trailing ellipsis ("…") to the label, signalling that the action needs more
     * input before it can happen (a dialog, popover or side panel the user fills in).
     * Use for items like "Subscribe…", "Duplicate…", "Rename…". Skip for direct actions,
     * confirm-only destructive actions ("Delete feature flag") and same-page navigations.
     * See the icon and ellipsis rule in frontend/src/design.md.
     */
    opensFloatingUi?: boolean
    /** Hover hint, typically the reason a disabled item can't be used. Applied as the native title. */
    tooltip?: string
}

/**
 * Pass `variant="destructive"` for any "Delete X" / "Archive X" / "Remove X" action so the
 * visual signal is consistent across PostHog scenes.
 */
export function SceneMenuBarItem({
    opensFloatingUi,
    tooltip,
    children,
    onClick,
    ...props
}: SceneMenuBarItemProps): JSX.Element {
    const indexScope = useContext(SceneMenuBarIndexContext)
    const handleClick = (): void => {
        const dataAttr = (props as Record<string, unknown>)['data-attr']
        captureSceneMenuBar('scene menu bar item clicked', {
            item: typeof dataAttr === 'string' ? dataAttr : typeof children === 'string' ? children : undefined,
        })
        onClick?.()
    }
    if (indexScope) {
        return (
            <SceneMenuBarIndexEntry
                disabled={!!props.disabled || !!props.disabledReason}
                destructive={props.variant === 'destructive'}
                opensFloatingUi={opensFloatingUi}
                onClick={handleClick}
            >
                {children}
            </SceneMenuBarIndexEntry>
        )
    }
    return (
        <MenubarItem title={tooltip} onClick={handleClick} {...props}>
            {children}
            {/*
              `-ms-2` cancels MenubarItem's parent flex `gap-2` so the ellipsis sits flush
              against the trailing edge of the label instead of getting a full gap inserted.
            */}
            {opensFloatingUi && (
                <span aria-hidden className="-ms-2">
                    …
                </span>
            )}
        </MenubarItem>
    )
}

/**
 * Use for toggle-style items (e.g. "Show debug panel", "Pin", "Favorite"). Renders a
 * checkmark indicator that reflects `checked` state.
 */
export function SceneMenuBarCheckboxItem(
    props: Omit<ComponentProps<typeof MenubarCheckboxItem>, 'onCheckedChange'> & {
        onCheckedChange?: (checked: boolean) => void
    }
): JSX.Element {
    const indexScope = useContext(SceneMenuBarIndexContext)
    if (indexScope) {
        const { checked, onCheckedChange, disabled, children } = props
        return (
            <SceneMenuBarIndexEntry
                kind="checkbox"
                checked={!!checked}
                disabled={disabled}
                onClick={() => onCheckedChange?.(!checked)}
            >
                {children}
            </SceneMenuBarIndexEntry>
        )
    }
    return <MenubarCheckboxItem {...props} />
}

type SceneMenuBarRadioValue = ComponentProps<typeof MenubarRadioGroup>['value']
type SceneMenuBarRadioIndex = {
    value?: SceneMenuBarRadioValue
    onValueChange?: (value: SceneMenuBarRadioValue) => void
}

const SceneMenuBarRadioIndexContext = createContext<SceneMenuBarRadioIndex | null>(null)

/**
 * Wrap multiple `SceneMenuBarRadioItem` instances to make them mutually-exclusive.
 * Bind via `value` + `onValueChange`.
 */
export function SceneMenuBarRadioGroup(
    props: Omit<ComponentProps<typeof MenubarRadioGroup>, 'onValueChange'> & SceneMenuBarRadioIndex
): JSX.Element {
    const indexScope = useContext(SceneMenuBarIndexContext)
    const radioIndex = useMemo(
        () => ({ value: props.value, onValueChange: props.onValueChange }),
        [props.value, props.onValueChange]
    )
    if (indexScope) {
        return (
            <SceneMenuBarRadioIndexContext.Provider value={radioIndex}>
                {props.children}
            </SceneMenuBarRadioIndexContext.Provider>
        )
    }
    return <MenubarRadioGroup {...props} />
}

/**
 * One of several mutually-exclusive options inside a `<SceneMenuBarRadioGroup>`.
 */
export function SceneMenuBarRadioItem(props: ComponentProps<typeof MenubarRadioItem>): JSX.Element {
    const indexScope = useContext(SceneMenuBarIndexContext)
    const radioGroup = useContext(SceneMenuBarRadioIndexContext)
    if (indexScope) {
        return (
            <SceneMenuBarIndexEntry
                kind="radio"
                checked={radioGroup?.value === props.value}
                disabled={props.disabled}
                onClick={() => radioGroup?.onValueChange?.(props.value)}
            >
                {props.children}
            </SceneMenuBarIndexEntry>
        )
    }
    return <MenubarRadioItem {...props} />
}

export function SceneMenuBarSeparator(props: ComponentProps<typeof MenubarSeparator>): JSX.Element | null {
    const indexScope = useContext(SceneMenuBarIndexContext)
    return indexScope ? null : <MenubarSeparator {...props} />
}

export function SceneMenuBarShortcut(props: ComponentProps<typeof MenubarShortcut>): JSX.Element | null {
    const indexScope = useContext(SceneMenuBarIndexContext)
    return indexScope ? null : <MenubarShortcut {...props} />
}

type SceneMenuBarSubMenuProps = {
    label: ReactNode
    children: ReactNode
    /**
     * Whether to prepend a blank icon slot to the trigger so the label aligns with sibling
     * items that have leading icons. Default true — opt out via `withIconBlank={false}`
     * when the trigger already supplies its own leading icon.
     */
    withIconBlank?: boolean
}

export function SceneMenuBarSubMenu({ label, children, withIconBlank = true }: SceneMenuBarSubMenuProps): JSX.Element {
    const indexScope = useContext(SceneMenuBarIndexContext)
    const labelText = indexScope ? textOf(label) : ''
    const subMenuScope = useMemo(
        () => indexScope && { ...indexScope, path: [...indexScope.path, labelText] },
        [indexScope, labelText]
    )
    if (subMenuScope) {
        return <SceneMenuBarIndexContext.Provider value={subMenuScope}>{children}</SceneMenuBarIndexContext.Provider>
    }
    return (
        <MenubarSub>
            <MenubarSubTrigger>
                {withIconBlank && <IconBlank />}
                {label}
            </MenubarSubTrigger>
            <MenubarSubContent>{children}</MenubarSubContent>
        </MenubarSub>
    )
}

type SceneMenuBarPopoverProps = {
    /** Trigger label — styled identically to a SceneMenuBarMenu trigger */
    label: SceneMenuBarLabel
    children: ReactNode
    dataAttr?: string
    align?: 'start' | 'center' | 'end'
    contentClassName?: string
}

/**
 * Drop-in alternative to `SceneMenuBarMenu` for menus whose content needs rich form controls
 * (text inputs, comboboxes, etc). Renders a Popover instead of a Menu — Menu.Popup intercepts
 * keystrokes for typeahead/arrow-nav which prevents text inputs from receiving input.
 *
 * Use for: Metadata-style panels with `<TagsCombobox>`, inline edit fields, free-form widgets.
 * Avoid for: lists of action items (use `SceneMenuBarMenu` so keyboard nav still works).
 *
 * Trade-off: Popover trigger does NOT participate in the Menubar's CompositeRoot, so
 * ArrowLeft/Right won't switch to/from it.
 */
export function SceneMenuBarPopover({
    label,
    children,
    dataAttr,
    align = 'start',
    contentClassName,
}: SceneMenuBarPopoverProps): JSX.Element | null {
    // Its form controls can't live inside a menu, so the folded "Menu" leaves it out and it stays in the bar.
    const folded = useContext(SceneMenuBarFoldContext)
    if (folded) {
        return null
    }
    return (
        <Popover>
            <PopoverTrigger data-attr={dataAttr} className={MENU_TRIGGER_CLASSES}>
                {label}
            </PopoverTrigger>
            <PopoverContent align={align} className={cn('w-80 p-2', contentClassName)}>
                {children}
            </PopoverContent>
        </Popover>
    )
}
