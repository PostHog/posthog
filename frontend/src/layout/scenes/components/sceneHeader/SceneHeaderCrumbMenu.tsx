import { router } from 'kea-router'
import { ReactNode, Suspense, useMemo, useState } from 'react'

import { IconChevronDown } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { lazyWithRetry } from 'lib/utils/retryImport'

// Every scene renders this caret, so a static import would put the switcher's popup code on each scene's eager path.
// The same caret is the Suspense fallback, so nothing moves when the chunk arrives.
const TodaySwitcherMenu = lazyWithRetry(() =>
    import('~/layout/today/TodaySwitcherMenu').then((m) => ({ default: m.TodaySwitcherMenu }))
)

export interface SceneHeaderCrumbMenuItem {
    key: string
    name: string
    path: string
    icon?: ReactNode
}

export interface SceneHeaderCrumbMenuGroup {
    label: string
    items: SceneHeaderCrumbMenuItem[]
}

export interface SceneHeaderCrumbMenuProps {
    label: string
    /** Places under headings, such as products by category. Without groups, `items` show under `label`. */
    groups?: SceneHeaderCrumbMenuGroup[]
    items?: SceneHeaderCrumbMenuItem[]
    currentKey?: string
    allLink?: { name: string; path: string }
    loading?: boolean
    onOpen?: () => void
}

const ALL_KEY = '__all__'

/**
 * The caret after a crumb or the scene name. It opens a search of the places at that level, grouped, and goes to the
 * one picked. Built on the top bar's switcher, so it searches, groups and resizes like the project menu.
 */
export function SceneHeaderCrumbMenu({
    label,
    groups,
    items,
    currentKey,
    allLink,
    loading,
    onOpen,
}: SceneHeaderCrumbMenuProps): JSX.Element {
    const [open, setOpen] = useState(false)
    const [search, setSearch] = useState('')

    const shownGroups = useMemo(() => {
        const query = search.trim().toLowerCase()
        return (groups ?? [{ label, items: items ?? [] }]).map((group) => ({
            label: group.label,
            rows: group.items
                .filter((item) => !query || item.name.toLowerCase().includes(query))
                .map((item) => ({
                    value: item.key,
                    label: item.name,
                    leading: item.icon ? (
                        <span className="flex size-4 shrink-0 items-center justify-center [&_svg]:size-4">
                            {item.icon}
                        </span>
                    ) : undefined,
                    dataAttr: 'scene-crumb-menu-item',
                    onSelect: () => {
                        setOpen(false)
                        router.actions.push(item.path)
                    },
                })),
        }))
    }, [groups, items, label, search])

    const trigger = (
        <Button
            variant="default"
            size="icon-xs"
            aria-label={`Switch ${label.toLowerCase()}`}
            className="-ms-1.5 h-7 w-5 shrink-0 text-subtle-foreground hover:text-foreground aria-expanded:text-foreground [&_svg]:size-3.5"
            data-attr="scene-crumb-menu"
        >
            <IconChevronDown />
        </Button>
    )

    return (
        <Suspense fallback={trigger}>
            <TodaySwitcherMenu
                trigger={trigger}
                open={open}
                onOpenChange={(next) => {
                    setOpen(next)
                    if (next) {
                        setSearch('')
                        onOpen?.()
                    }
                }}
                searchValue={search}
                onSearchChange={setSearch}
                searchPlaceholder={`Search ${label.toLowerCase()}`}
                noMatchLabel={loading ? 'Loading…' : `No ${label.toLowerCase()} match your search`}
                groups={shownGroups}
                actions={
                    allLink
                        ? [
                              {
                                  value: ALL_KEY,
                                  label: allLink.name,
                                  dataAttr: 'scene-crumb-menu-all',
                                  onSelect: () => {
                                      setOpen(false)
                                      router.actions.push(allLink.path)
                                  },
                              },
                          ]
                        : []
                }
                selectedValue={currentKey ?? null}
                defaultWidth={280}
                resizeKey={`scene-crumb-menu-${label.toLowerCase()}`}
            />
        </Suspense>
    )
}
