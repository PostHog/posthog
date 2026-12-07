import { MouseEvent, ReactNode, createContext, isValidElement, useContext, useLayoutEffect, useState } from 'react'

import {
    DropdownMenuInput,
    DropdownMenuList,
    MenubarCheckboxItem,
    MenubarGroup,
    MenubarItem,
    MenubarLabel,
    MenubarRadioGroup,
    MenubarRadioItem,
} from '@posthog/quill'

/**
 * Menu items only mount while their menu is open, so search can't read them from the open popups.
 * Under the two-row header each menu also renders its children once into a hidden index, where the
 * SceneMenuBar primitives render a hidden button per item instead of a menu row. Search reads those
 * buttons, and choosing a result clicks one, which runs the item's own handler.
 */
const INDEX_ITEM_ATTR = 'data-scene-menu-search-item'

export const SceneMenuBarSearchContext = createContext<{
    root: HTMLElement | null
    /**
     * Whether the bar sits in the scene header's title row. There the header decides when the menus fold, through its
     * `data-fold-*` attributes. Elsewhere they fold at a fixed container width.
     */
    inTitleRow?: boolean
} | null>(null)

export type SceneMenuBarIndexScope = { menu: string; path: string[] }

export const SceneMenuBarIndexContext = createContext<SceneMenuBarIndexScope | null>(null)

/** True inside the single "Menu" a narrow scene folds its menus into. */
export const SceneMenuBarFoldContext = createContext(false)

export type SceneMenuBarIndexKind = 'item' | 'checkbox' | 'radio'

type SceneMenuBarIndexEntryProps = {
    kind?: SceneMenuBarIndexKind
    checked?: boolean
    disabled?: boolean
    destructive?: boolean
    opensFloatingUi?: boolean
    onClick: (event: MouseEvent<HTMLButtonElement>) => void
    children: ReactNode
}

export function SceneMenuBarIndexEntry({
    kind = 'item',
    checked,
    disabled,
    destructive,
    opensFloatingUi,
    onClick,
    children,
}: SceneMenuBarIndexEntryProps): JSX.Element | null {
    const scope = useContext(SceneMenuBarIndexContext)
    if (!scope) {
        return null
    }
    return (
        <button
            type="button"
            hidden
            tabIndex={-1}
            {...{ [INDEX_ITEM_ATTR]: '' }}
            data-menu={scope.menu}
            data-path={JSON.stringify(scope.path)}
            data-kind={kind}
            data-checked={kind === 'item' ? undefined : String(!!checked)}
            data-destructive={destructive ? '' : undefined}
            data-ellipsis={opensFloatingUi ? '' : undefined}
            disabled={disabled}
            onClick={onClick}
        >
            {children}
        </button>
    )
}

/** Base UI change handlers take event details the hidden index can't produce, so it passes a stand-in. */
export function indexEventDetails<T>(event: MouseEvent): T {
    return {
        reason: 'item-press',
        event: event.nativeEvent,
        trigger: event.currentTarget,
        cancel: () => {},
        allowPropagation: () => {},
        isCanceled: false,
        isPropagationAllowed: false,
    } as unknown as T
}

export function textOf(node: ReactNode): string {
    if (typeof node === 'string' || typeof node === 'number') {
        return String(node)
    }
    if (Array.isArray(node)) {
        return node.map(textOf).join('')
    }
    if (isValidElement<{ children?: ReactNode }>(node)) {
        return textOf(node.props.children)
    }
    return ''
}

export function useSceneMenuBarIndexCount(index: HTMLElement | null, menu?: string): number | null {
    const [count, setCount] = useState<number | null>(null)
    useLayoutEffect(() => {
        if (!index) {
            return
        }
        const selector = menu ? `[${INDEX_ITEM_ATTR}][data-menu="${CSS.escape(menu)}"]` : `[${INDEX_ITEM_ATTR}]`
        const update = (): void => setCount(index.querySelectorAll(selector).length)
        update()
        const observer = new MutationObserver(update)
        observer.observe(index, { childList: true, subtree: true })
        return () => observer.disconnect()
    }, [index, menu])
    return count
}

type SceneMenuBarSearchHit = {
    element: HTMLButtonElement
    menu: string
    path: string[]
    label: string
    kind: SceneMenuBarIndexKind
    checked: boolean
    disabled: boolean
    destructive: boolean
    opensFloatingUi: boolean
}

function readHit(element: HTMLButtonElement): SceneMenuBarSearchHit {
    let path: string[] = []
    try {
        path = JSON.parse(element.dataset.path ?? '[]')
    } catch {
        path = []
    }
    return {
        element,
        menu: element.dataset.menu ?? '',
        path,
        label: (element.textContent ?? '').replace(/\s+/g, ' ').trim(),
        kind: (element.dataset.kind as SceneMenuBarIndexKind | undefined) ?? 'item',
        checked: element.dataset.checked === 'true',
        disabled: element.disabled,
        destructive: element.dataset.destructive !== undefined,
        opensFloatingUi: element.dataset.ellipsis !== undefined,
    }
}

function searchSceneMenuBar(
    root: HTMLElement | null,
    query: string,
    currentMenu: string | null
): { menu: string; hits: SceneMenuBarSearchHit[] }[] {
    if (!root) {
        return []
    }
    const needle = query.toLowerCase()
    const groups = new Map<string, SceneMenuBarSearchHit[]>()
    if (currentMenu) {
        groups.set(currentMenu, [])
    }
    root.querySelectorAll<HTMLButtonElement>(`[${INDEX_ITEM_ATTR}]`).forEach((element) => {
        const hit = readHit(element)
        if (!hit.label || ![...hit.path, hit.label].join(' ').toLowerCase().includes(needle)) {
            return
        }
        groups.set(hit.menu, [...(groups.get(hit.menu) ?? []), hit])
    })
    return [...groups.entries()].filter(([, hits]) => hits.length > 0).map(([menu, hits]) => ({ menu, hits }))
}

function SceneMenuBarSearchResult({ hit }: { hit: SceneMenuBarSearchHit }): JSX.Element {
    const run = (): void => hit.element.click()
    const content = (
        <>
            {hit.path.length > 0 && <span className="text-muted-foreground">{hit.path.join(' › ')} ›</span>}
            <span>
                {hit.label}
                {hit.opensFloatingUi && '…'}
            </span>
        </>
    )
    if (hit.kind === 'checkbox') {
        return (
            <MenubarCheckboxItem checked={hit.checked} disabled={hit.disabled} closeOnClick onCheckedChange={run}>
                {content}
            </MenubarCheckboxItem>
        )
    }
    if (hit.kind === 'radio') {
        return (
            <MenubarRadioGroup value={hit.checked ? 'chosen' : null}>
                <MenubarRadioItem value="chosen" disabled={hit.disabled} closeOnClick onClick={run}>
                    {content}
                </MenubarRadioItem>
            </MenubarRadioGroup>
        )
    }
    return (
        <MenubarItem variant={hit.destructive ? 'destructive' : 'default'} disabled={hit.disabled} onClick={run}>
            {content}
        </MenubarItem>
    )
}

type SceneMenuBarSearchPanelProps = {
    /** The menu this panel belongs to, listed first in results. Null for the folded "Menu". */
    menu: string | null
    query: string
    children: ReactNode
}

export function SceneMenuBarSearchPanel({ menu, query, children }: SceneMenuBarSearchPanelProps): JSX.Element {
    const search = useContext(SceneMenuBarSearchContext)
    const trimmed = query.trim()
    const groups = trimmed ? searchSceneMenuBar(search?.root ?? null, trimmed, menu) : []

    return (
        <>
            <DropdownMenuInput placeholder="Search all menus" aria-label="Search all menus" />
            <DropdownMenuList>
                {!trimmed ? (
                    children
                ) : groups.length === 0 ? (
                    <div className="px-2 py-1.5 text-xs text-muted-foreground">
                        No menu item matches “{trimmed}” on this page.
                    </div>
                ) : (
                    groups.map((group) => (
                        <MenubarGroup key={group.menu}>
                            <MenubarLabel>{group.menu}</MenubarLabel>
                            {group.hits.map((hit, index) => (
                                <SceneMenuBarSearchResult key={index} hit={hit} />
                            ))}
                        </MenubarGroup>
                    ))
                )}
            </DropdownMenuList>
        </>
    )
}
