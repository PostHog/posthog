import { MenuIcon } from 'lucide-react'
import * as React from 'react'

import {
    cn,
    DropdownMenuEmpty,
    DropdownMenuFilterProvider,
    DropdownMenuInput,
    DropdownMenuList,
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
    MenubarSub,
    MenubarSubContent,
    MenubarSubTrigger,
    MenubarTrigger,
} from '@posthog/quill-primitives'

/*
 * Menu items only mount while their menu is open, so a search cannot read them from the open popups. Each menu
 * therefore renders its children a second time into a hidden index. There, every item renders nothing and registers
 * its label, state and handler in the bar's registry instead. The search reads the registry, and picking a result runs
 * the item's own handler.
 */

type EntryKind = 'item' | 'checkbox' | 'radio'

type MenubarItemRender = React.ComponentProps<typeof MenubarItem>['render']

interface RegistryEntry {
    id: string
    menu: string
    path: string[]
    label: string
    kind: EntryKind
    checked: boolean
    disabledReason: React.ReactNode
    disabled: boolean
    destructive: boolean
    run: () => void
    // The item's `render` element at the time the results render, so an item that is a link stays a link there.
    getRender: () => MenubarItemRender | undefined
}

class Registry {
    private entries = new Map<string, RegistryEntry>()
    private listeners = new Set<() => void>()
    private snapshot: RegistryEntry[] = []
    private scheduled = false

    // A Map keeps the first insertion order when a key is set again, so an item that changes state keeps its place.
    set(id: string, entry: RegistryEntry): void {
        this.entries.set(id, entry)
        this.emit()
    }

    delete(id: string): void {
        if (this.entries.delete(id)) {
            this.emit()
        }
    }

    subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }

    getSnapshot = (): RegistryEntry[] => this.snapshot

    // Every item registers in the same commit, so the listeners hear about it once.
    private emit(): void {
        if (this.scheduled) {
            return
        }
        this.scheduled = true
        queueMicrotask(() => {
            this.scheduled = false
            this.snapshot = [...this.entries.values()]
            this.listeners.forEach((listener) => listener())
        })
    }
}

const RegistryContext = React.createContext<Registry | null>(null)

function useEntries(): RegistryEntry[] {
    const registry = React.useContext(RegistryContext)
    if (!registry) {
        throw new Error('SearchableMenubar parts must be used inside a SearchableMenubar.')
    }
    return React.useSyncExternalStore(registry.subscribe, registry.getSnapshot, registry.getSnapshot)
}

interface IndexScope {
    menu: string
    path: string[]
}

const IndexScopeContext = React.createContext<IndexScope | null>(null)

const FoldContext = React.createContext(false)

// Whether the bar shows one "Menu" or a trigger per menu. The bar mounts only the triggers it shows, because the
// menubar's tab stop moves only when a trigger mounts or unmounts. A trigger hidden with CSS keeps the tab stop, and
// Tab then skips the whole bar.
const BarFoldedContext = React.createContext(false)

function textOf(node: React.ReactNode): string {
    if (typeof node === 'string' || typeof node === 'number') {
        return String(node)
    }
    if (Array.isArray(node)) {
        return node.map(textOf).join('')
    }
    if (React.isValidElement<{ children?: React.ReactNode }>(node)) {
        return textOf(node.props.children)
    }
    return ''
}

const PATH_SEPARATOR = '\u0000'

function useRegister(
    entry: Omit<RegistryEntry, 'id' | 'menu' | 'path' | 'run' | 'label' | 'getRender'> & {
        label: React.ReactNode
        searchLabel?: string
        render?: MenubarItemRender
    },
    run: () => void
): IndexScope | null {
    const scope = React.useContext(IndexScopeContext)
    const registry = React.useContext(RegistryContext)
    const id = React.useId()
    const latest = React.useRef({ run, disabledReason: entry.disabledReason, render: entry.render })
    latest.current = { run, disabledReason: entry.disabledReason, render: entry.render }
    const label = (entry.searchLabel ?? textOf(entry.label)).replace(/\s+/g, ' ').trim()
    // Strings stand in for the scope's path and the disabled reason, which are new objects on every render.
    const menu = scope?.menu
    const pathKey = scope?.path.join(PATH_SEPARATOR) ?? ''
    const reasonKey = typeof entry.disabledReason === 'string' ? entry.disabledReason : !!entry.disabledReason
    const { kind, checked, disabled, destructive } = entry

    React.useLayoutEffect(() => {
        if (menu === undefined || !registry) {
            return
        }
        registry.set(id, {
            id,
            menu,
            path: pathKey ? pathKey.split(PATH_SEPARATOR) : [],
            label,
            kind,
            checked,
            disabled,
            disabledReason: latest.current.disabledReason,
            destructive,
            run: () => latest.current.run(),
            getRender: () => latest.current.render,
        })
    }, [registry, id, menu, pathKey, label, kind, checked, disabled, destructive, reasonKey])

    React.useLayoutEffect(() => {
        if (menu === undefined || !registry) {
            return
        }
        return () => registry.delete(id)
    }, [registry, id, menu])

    return scope
}

const SEARCH_PLACEHOLDER = 'Search all menus'

const CONTENT_CLASSES = 'w-max min-w-64 *:max-h-(--available-height)'

function SearchResults({ query, currentMenu }: { query: string; currentMenu: string | null }): React.ReactElement {
    const entries = useEntries()
    const needle = query.toLowerCase()
    const groups = new Map<string, RegistryEntry[]>()
    if (currentMenu) {
        groups.set(currentMenu, [])
    }
    for (const entry of entries) {
        if (entry.label && [...entry.path, entry.label].join(' ').toLowerCase().includes(needle)) {
            groups.set(entry.menu, [...(groups.get(entry.menu) ?? []), entry])
        }
    }
    const shown = [...groups.entries()].filter(([, hits]) => hits.length > 0)

    return (
        <>
            {shown.map(([menu, hits]) => (
                <MenubarGroup key={menu}>
                    <MenubarLabel>{menu}</MenubarLabel>
                    {hits.map((hit) => (
                        <SearchResult key={hit.id} hit={hit} />
                    ))}
                </MenubarGroup>
            ))}
        </>
    )
}

function SearchResult({ hit }: { hit: RegistryEntry }): React.ReactElement {
    const content = (
        <>
            {hit.path.length > 0 && <span className="text-muted-foreground">{hit.path.join(' › ')} ›</span>}
            <span>{hit.label}</span>
        </>
    )
    if (hit.kind === 'checkbox') {
        return (
            <MenubarCheckboxItem
                checked={hit.checked}
                disabled={hit.disabled}
                disabledReason={hit.disabledReason}
                closeOnClick
                onCheckedChange={hit.run}
            >
                {content}
            </MenubarCheckboxItem>
        )
    }
    if (hit.kind === 'radio') {
        return (
            <MenubarRadioGroup value={hit.checked ? 'chosen' : null}>
                <MenubarRadioItem
                    value="chosen"
                    disabled={hit.disabled}
                    disabledReason={hit.disabledReason}
                    closeOnClick
                    onClick={hit.run}
                >
                    {content}
                </MenubarRadioItem>
            </MenubarRadioGroup>
        )
    }
    return (
        <MenubarItem
            variant={hit.destructive ? 'destructive' : 'default'}
            disabled={hit.disabled}
            disabledReason={hit.disabledReason}
            render={hit.getRender()}
            onClick={hit.run}
        >
            {content}
        </MenubarItem>
    )
}

function SearchableContent({
    currentMenu,
    query,
    align,
    className,
    children,
}: {
    currentMenu: string | null
    query: string
    align?: 'start' | 'center' | 'end'
    className?: string
    children: React.ReactNode
}): React.ReactElement {
    const trimmed = query.trim()
    return (
        <MenubarContent flush align={align} className={cn(CONTENT_CLASSES, className)}>
            <DropdownMenuInput placeholder={SEARCH_PLACEHOLDER} aria-label={SEARCH_PLACEHOLDER} />
            {trimmed && <DropdownMenuEmpty>No menu item matches “{trimmed}”.</DropdownMenuEmpty>}
            <DropdownMenuList>
                {trimmed ? <SearchResults query={trimmed} currentMenu={currentMenu} /> : children}
            </DropdownMenuList>
        </MenubarContent>
    )
}

export interface SearchableMenubarProps extends Omit<React.ComponentProps<typeof Menubar>, 'children'> {
    children: React.ReactNode
    folded?: boolean | 'icon'
}

export const SearchableMenubar = React.forwardRef<HTMLDivElement, SearchableMenubarProps>(function SearchableMenubar(
    { children, folded = false, className, ...props },
    ref
) {
    const [registry] = React.useState(() => new Registry())
    const entries = React.useSyncExternalStore(registry.subscribe, registry.getSnapshot, registry.getSnapshot)
    const [query, setQuery] = React.useState('')

    return (
        <RegistryContext.Provider value={registry}>
            <BarFoldedContext.Provider value={!!folded}>
                <Menubar
                    ref={ref}
                    data-slot="searchable-menubar"
                    data-folded={folded ? '' : undefined}
                    className={cn('h-auto gap-0.5 p-0', className)}
                    {...props}
                >
                    {folded && (
                        <DropdownMenuFilterProvider filter={null} value={query} onValueChange={setQuery} autoHighlight>
                            <MenubarMenu>
                                <MenubarTrigger
                                    data-slot="searchable-menubar-fold"
                                    className={cn('cursor-pointer gap-1.5', entries.length === 0 && 'invisible')}
                                >
                                    <MenuIcon aria-hidden />
                                    <span
                                        data-slot="searchable-menubar-fold-label"
                                        className={folded === 'icon' ? 'sr-only' : undefined}
                                    >
                                        Menu
                                    </span>
                                </MenubarTrigger>
                                <SearchableContent currentMenu={null} query={query}>
                                    <FoldContext.Provider value={true}>{children}</FoldContext.Provider>
                                </SearchableContent>
                            </MenubarMenu>
                        </DropdownMenuFilterProvider>
                    )}
                    {children}
                </Menubar>
            </BarFoldedContext.Provider>
        </RegistryContext.Provider>
    )
})

export interface SearchableMenubarMenuProps {
    label: string
    children: React.ReactNode
    align?: 'start' | 'center' | 'end'
    contentClassName?: string
    'data-attr'?: string
}

export function SearchableMenubarMenu({
    label,
    children,
    align = 'start',
    contentClassName,
    'data-attr': dataAttr,
}: SearchableMenubarMenuProps): React.ReactElement | null {
    const folded = React.useContext(FoldContext)
    const barFolded = React.useContext(BarFoldedContext)
    const entries = useEntries()
    const hasItems = entries.some((entry) => entry.menu === label)
    const [query, setQuery] = React.useState('')
    const scope = React.useMemo(() => ({ menu: label, path: [] }), [label])

    if (folded) {
        // The bar's own copy of this menu keeps the index, so the copy in the fold only shows the items.
        return hasItems ? (
            <MenubarSub>
                <MenubarSubTrigger data-attr={dataAttr}>{label}</MenubarSubTrigger>
                <MenubarSubContent className={CONTENT_CLASSES}>{children}</MenubarSubContent>
            </MenubarSub>
        ) : null
    }

    return (
        <>
            <div hidden data-slot="searchable-menubar-index">
                <IndexScopeContext.Provider value={scope}>{children}</IndexScopeContext.Provider>
            </div>
            {hasItems && !barFolded && (
                <DropdownMenuFilterProvider filter={null} value={query} onValueChange={setQuery} autoHighlight>
                    <MenubarMenu>
                        <MenubarTrigger
                            data-slot="searchable-menubar-trigger"
                            data-attr={dataAttr}
                            className="cursor-pointer"
                        >
                            {label}
                        </MenubarTrigger>
                        <SearchableContent currentMenu={label} query={query} align={align} className={contentClassName}>
                            {children}
                        </SearchableContent>
                    </MenubarMenu>
                </DropdownMenuFilterProvider>
            )}
        </>
    )
}

interface SearchableItemExtras {
    searchLabel?: string
}

export type SearchableMenubarItemProps = Omit<React.ComponentProps<typeof MenubarItem>, 'onClick'> &
    SearchableItemExtras & {
        onClick?: () => void
    }

export function SearchableMenubarItem({
    searchLabel,
    onClick,
    ...props
}: SearchableMenubarItemProps): React.ReactElement | null {
    const scope = useRegister(
        {
            label: props.children,
            searchLabel,
            kind: 'item',
            checked: false,
            disabled: !!props.disabled,
            disabledReason: props.disabledReason,
            destructive: props.variant === 'destructive',
            render: props.render,
        },
        () => onClick?.()
    )
    return scope ? null : <MenubarItem onClick={() => onClick?.()} {...props} />
}

export type SearchableMenubarCheckboxItemProps = Omit<
    React.ComponentProps<typeof MenubarCheckboxItem>,
    'onCheckedChange' | 'checked'
> &
    SearchableItemExtras & {
        checked: boolean
        onCheckedChange?: (checked: boolean) => void
    }

export function SearchableMenubarCheckboxItem({
    searchLabel,
    checked,
    onCheckedChange,
    ...props
}: SearchableMenubarCheckboxItemProps): React.ReactElement | null {
    const scope = useRegister(
        {
            label: props.children,
            searchLabel,
            kind: 'checkbox',
            checked,
            disabled: !!props.disabled,
            disabledReason: props.disabledReason,
            destructive: false,
        },
        () => onCheckedChange?.(!checked)
    )
    return scope ? null : (
        <MenubarCheckboxItem
            checked={checked}
            onCheckedChange={(next: boolean) => onCheckedChange?.(next)}
            {...props}
        />
    )
}

interface RadioGroupState {
    value: string | null
    onValueChange?: (value: string) => void
}

const RadioGroupContext = React.createContext<RadioGroupState | null>(null)

export interface SearchableMenubarRadioGroupProps {
    value: string | null
    onValueChange?: (value: string) => void
    children: React.ReactNode
}

export function SearchableMenubarRadioGroup({
    value,
    onValueChange,
    children,
}: SearchableMenubarRadioGroupProps): React.ReactElement {
    const scope = React.useContext(IndexScopeContext)
    const state = React.useMemo(() => ({ value, onValueChange }), [value, onValueChange])
    return (
        <RadioGroupContext.Provider value={state}>
            {scope ? (
                children
            ) : (
                <MenubarRadioGroup value={value} onValueChange={(next: string) => onValueChange?.(next)}>
                    {children}
                </MenubarRadioGroup>
            )}
        </RadioGroupContext.Provider>
    )
}

export type SearchableMenubarRadioItemProps = Omit<React.ComponentProps<typeof MenubarRadioItem>, 'value'> &
    SearchableItemExtras & {
        value: string
    }

export function SearchableMenubarRadioItem({
    searchLabel,
    ...props
}: SearchableMenubarRadioItemProps): React.ReactElement | null {
    const group = React.useContext(RadioGroupContext)
    const scope = useRegister(
        {
            label: props.children,
            searchLabel,
            kind: 'radio',
            checked: group?.value === props.value,
            disabled: !!props.disabled,
            disabledReason: props.disabledReason,
            destructive: false,
        },
        () => group?.onValueChange?.(props.value)
    )
    return scope ? null : <MenubarRadioItem {...props} />
}

export interface SearchableMenubarSubProps {
    label: React.ReactNode
    children: React.ReactNode
}

export function SearchableMenubarSub({ label, children }: SearchableMenubarSubProps): React.ReactElement {
    const scope = React.useContext(IndexScopeContext)
    const labelText = textOf(label).trim()
    const subScope = React.useMemo(() => scope && { ...scope, path: [...scope.path, labelText] }, [scope, labelText])
    if (subScope) {
        return <IndexScopeContext.Provider value={subScope}>{children}</IndexScopeContext.Provider>
    }
    return (
        <MenubarSub>
            <MenubarSubTrigger>{label}</MenubarSubTrigger>
            <MenubarSubContent>{children}</MenubarSubContent>
        </MenubarSub>
    )
}

export interface SearchableMenubarGroupProps {
    label: string
    children: React.ReactNode
}

export function SearchableMenubarGroup({ label, children }: SearchableMenubarGroupProps): React.ReactElement {
    const scope = React.useContext(IndexScopeContext)
    const groupScope = React.useMemo(() => scope && { ...scope, path: [...scope.path, label] }, [scope, label])
    if (groupScope) {
        return <IndexScopeContext.Provider value={groupScope}>{children}</IndexScopeContext.Provider>
    }
    return (
        <MenubarGroup>
            <MenubarLabel>{label}</MenubarLabel>
            {children}
        </MenubarGroup>
    )
}

export function SearchableMenubarSeparator(
    props: React.ComponentProps<typeof MenubarSeparator>
): React.ReactElement | null {
    const scope = React.useContext(IndexScopeContext)
    // Items that render nothing can leave this separator at an edge of the menu, or right after another one.
    return scope ? null : (
        <MenubarSeparator
            {...props}
            className={cn('first:hidden last:hidden [[role=separator]+&]:hidden', props.className)}
        />
    )
}
