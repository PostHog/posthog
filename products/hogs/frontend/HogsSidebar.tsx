import './hogsWorkspace.scss'
import './hogsSidebar.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { KeyboardEvent, PointerEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import {
    IconBell,
    IconChevronDown,
    IconEllipsis,
    IconFolder,
    IconFolderOpen,
    IconPlus,
    IconSearch,
} from '@posthog/icons'
import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Input,
    DropdownMenu,
    DropdownMenuTrigger,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSub,
    DropdownMenuSubTrigger,
    DropdownMenuSubContent,
    DropdownMenuSeparator,
} from '@posthog/quill'

import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { stripMarkdown } from 'lib/utils/markdown'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { HogLoadError } from './HogLoadError'
import { HogPortrait } from './HogPortrait'
import { HogRowsSkeleton } from './HogRowsSkeleton'
import { HogSection, hogContext, hogPreview, hogUrl, sectionItems, sections } from './hogSections'
import { HogSettings } from './HogSettings'
import { hogsLogic } from './hogsLogic'
import { HogSnapshot, conversation, hogWorking } from './replica'
import {
    Arrangement,
    Drop,
    SidebarSection,
    apply,
    dropForTarget,
    membersOf,
    mergeWithPresent,
    preserveUnavailable,
    unchanged,
    ungroup,
} from './sidebarArrangement'
import { useDocumentSlot } from './useHogHeaderActions'

interface SidebarDrag {
    kind: Drop['kind']
    id: string
    pointerId: number
    captureTarget: Element
    startX: number
    startY: number
    bounds: DOMRect
    x: number
    y: number
}

function dropHint(
    list: HTMLDivElement,
    arrangement: Arrangement,
    { kind, id, x, y }: SidebarDrag
): { drop: Drop; top: number } | undefined {
    const target = document.elementFromPoint(x, y)?.closest<HTMLElement>('[data-sidebar-hog], [data-sidebar-section]')
    if (!target || !list.contains(target)) {
        return undefined
    }

    const bounds = target.getBoundingClientRect()
    const fraction = (y - bounds.top) / bounds.height
    const section = target.dataset.sidebarSection
    const details = target.closest('details')
    const drop = dropForTarget(
        arrangement,
        kind,
        section === undefined
            ? { kind: 'item', id: target.dataset.sidebarHog ?? '', fraction }
            : { kind: 'section', id: section, fraction, folded: details?.open === false }
    )
    if (!drop || unchanged(arrangement, id, drop)) {
        return undefined
    }

    const below = section !== undefined && drop.kind === 'item' ? drop.section !== null : fraction > 0.5
    const bottom = drop.kind === 'section' ? (details ?? target).getBoundingClientRect().bottom : bounds.bottom
    const edge = below ? bottom : bounds.top
    return { drop, top: Math.max(1, edge - list.getBoundingClientRect().top + list.scrollTop) }
}

function useSidebarDrag(
    arrangement: Arrangement,
    onDrop: (id: string, drop: Drop) => void
): {
    listRef: React.RefObject<HTMLDivElement>
    cardRef: React.RefObject<HTMLDivElement>
    lineRef: React.RefObject<HTMLDivElement>
    lifted: Pick<SidebarDrag, 'kind' | 'id'> | undefined
    listHandlers: React.HTMLAttributes<HTMLDivElement>
} {
    const listRef = useRef<HTMLDivElement>(null)
    const cardRef = useRef<HTMLDivElement>(null)
    const lineRef = useRef<HTMLDivElement>(null)
    const gesture = useRef<SidebarDrag | null>(null)
    const suppressClick = useRef(false)
    const [lifted, setLifted] = useState<Pick<SidebarDrag, 'kind' | 'id'>>()

    const cancel = useCallback((): void => {
        gesture.current = null
        setLifted(undefined)
    }, [])

    useEffect(() => {
        const onKeyDown = (event: globalThis.KeyboardEvent): void => {
            if (event.key === 'Escape' && gesture.current) {
                event.preventDefault()
                event.stopPropagation()
                cancel()
            }
        }
        window.addEventListener('keydown', onKeyDown, true)
        window.addEventListener('blur', cancel)
        return () => {
            window.removeEventListener('keydown', onKeyDown, true)
            window.removeEventListener('blur', cancel)
        }
    }, [cancel])

    const updateLifted = useCallback(
        (pointer: SidebarDrag, list: HTMLDivElement): void => {
            const card = cardRef.current
            const line = lineRef.current
            if (!card || !line) {
                return
            }
            const { bounds, x, y } = pointer
            card.style.width = `${Math.min(bounds.width, 240)}px`
            card.style.transform = `translate3d(${x + 12}px, ${y + 10}px, 0)`

            const hint = dropHint(list, arrangement, pointer)
            line.hidden = !hint
            if (hint) {
                line.style.top = `${hint.top}px`
            }
        },
        [arrangement]
    )

    useLayoutEffect(() => {
        if (lifted && gesture.current && listRef.current) {
            updateLifted(gesture.current, listRef.current)
        }
    }, [lifted, updateLifted])

    const dragging = !!lifted
    useEffect(() => {
        if (!dragging) {
            return
        }
        let frame: number
        const scroll = (): void => {
            const list = listRef.current
            const pointer = gesture.current
            if (!list || !pointer) {
                return
            }
            if (!pointer.captureTarget.hasPointerCapture(pointer.pointerId)) {
                cancel()
                return
            }
            const { top, bottom, left, right } = list.getBoundingClientRect()
            const { x, y } = pointer
            if (x >= left && x <= right && y >= top && y <= bottom) {
                const edge = 36
                const up = Math.max(0, edge - (y - top)) / edge
                const down = Math.max(0, edge - (bottom - y)) / edge
                const step = Math.round((down - up) * 16)
                if (step) {
                    const before = list.scrollTop
                    list.scrollTop += step
                    if (list.scrollTop !== before) {
                        updateLifted(pointer, list)
                    }
                }
            }
            frame = requestAnimationFrame(scroll)
        }
        frame = requestAnimationFrame(scroll)
        return () => cancelAnimationFrame(frame)
    }, [cancel, dragging, updateLifted])

    const onPointerDown = (event: PointerEvent<HTMLDivElement>): void => {
        const previous = gesture.current
        if (!event.isPrimary || event.button !== 0 || previous?.captureTarget.hasPointerCapture(previous.pointerId)) {
            return
        }
        if (previous) {
            cancel()
        }
        suppressClick.current = false
        const target = event.target
        if (
            !(target instanceof Element) ||
            target.closest('button') ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey
        ) {
            return
        }
        const row = target.closest<HTMLElement>('[data-sidebar-hog], [data-sidebar-section]')
        const id = row?.dataset.sidebarHog ?? row?.dataset.sidebarSection
        if (!row || id === undefined || !event.currentTarget.contains(row)) {
            return
        }
        target.setPointerCapture(event.pointerId)
        gesture.current = {
            kind: row.dataset.sidebarHog === undefined ? 'section' : 'item',
            id,
            pointerId: event.pointerId,
            captureTarget: target,
            startX: event.clientX,
            startY: event.clientY,
            bounds: row.getBoundingClientRect(),
            x: event.clientX,
            y: event.clientY,
        }
    }

    return {
        listRef,
        cardRef,
        lineRef,
        lifted,
        listHandlers: {
            onPointerDownCapture: onPointerDown,
            onPointerMove: (event) => {
                const pointer = gesture.current
                if (!pointer || pointer.pointerId !== event.pointerId) {
                    return
                }
                pointer.x = event.clientX
                pointer.y = event.clientY
                if (suppressClick.current) {
                    updateLifted(pointer, event.currentTarget)
                } else if (Math.hypot(pointer.x - pointer.startX, pointer.y - pointer.startY) >= 4) {
                    suppressClick.current = true
                    setLifted({ kind: pointer.kind, id: pointer.id })
                }
            },
            onPointerUp: (event) => {
                const pointer = gesture.current
                if (!pointer || pointer.pointerId !== event.pointerId) {
                    return
                }
                const hint =
                    suppressClick.current &&
                    dropHint(event.currentTarget, arrangement, { ...pointer, x: event.clientX, y: event.clientY })
                cancel()
                if (hint) {
                    onDrop(pointer.id, hint.drop)
                }
            },
            onPointerCancel: (event) => {
                if (event.pointerId === gesture.current?.pointerId) {
                    cancel()
                }
            },
            onLostPointerCapture: (event) => {
                if (event.pointerId === gesture.current?.pointerId) {
                    cancel()
                }
            },
            onClickCapture: (event) => {
                if (suppressClick.current && event.detail > 0) {
                    event.preventDefault()
                    event.stopPropagation()
                }
            },
            onDragStartCapture: (event) => {
                if (gesture.current) {
                    event.preventDefault()
                }
            },
            onScroll: (event) => {
                if (gesture.current && suppressClick.current) {
                    updateLifted(gesture.current, event.currentTarget)
                }
            },
        },
    }
}

function SidebarContents({ project, user }: { project: number; user: string }): JSX.Element {
    const { hogs, archivedHogs, error } = useValues(hogsLogic({ project }))
    const { location } = useValues(router)
    const [folders, setFolders] = useLocalStorage<SidebarSection[]>(`hogs.folders.${user}.${project}`, [])
    const [looseOrder, setLooseOrder] = useLocalStorage<string[]>(`hogs.loose.${user}.${project}`, [])
    const [query, setQuery] = useState('')
    const [editing, setEditing] = useState<string>()
    const [pendingMove, setPendingMove] = useState<string>()
    const [folderName, setFolderName] = useState('')
    const closeSectionDialog = (): void => {
        setPendingMove(undefined)
        setEditing(undefined)
    }
    const [settings, setSettings] = useState<string>()
    const searchInput = useRef<HTMLInputElement>(null)
    const resultList = useRef<HTMLDivElement>(null)
    const closeSearch = (): void => {
        setQuery('')
        searchInput.current?.focus()
    }
    const stepResults = (e: KeyboardEvent, from: Element | null): void => {
        const links = [...(resultList.current?.querySelectorAll<HTMLAnchorElement>('a') ?? [])]
        const at = from ? links.indexOf(from as HTMLAnchorElement) : -1
        if (e.key === 'Escape') {
            e.preventDefault()
            closeSearch()
        } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault()
            const next = at + (e.key === 'ArrowDown' ? 1 : -1)
            if (next < 0) {
                searchInput.current?.focus()
            } else {
                links[Math.min(next, links.length - 1)]?.focus()
            }
        }
    }
    const previews = useMemo(
        () =>
            Object.fromEntries(
                [...Object.values(hogs ?? {}), ...Object.values(archivedHogs)].map((snapshot) => [
                    snapshot.state.topic.id,
                    hogPreview(snapshot),
                ])
            ),
        [hogs, archivedHogs]
    )
    const present = useMemo(
        () =>
            Object.values(hogs ?? {})
                .sort(
                    (a, b) =>
                        (previews[b.state.topic.id]?.at ?? '').localeCompare(previews[a.state.topic.id]?.at ?? '') ||
                        a.state.topic.name.localeCompare(b.state.topic.name)
                )
                .map((hog) => hog.state.topic.id),
        [hogs, previews]
    )
    const stored = useMemo(
        () => ({
            loose: Array.isArray(looseOrder) ? looseOrder.filter((id) => typeof id === 'string') : [],
            sections: Array.isArray(folders)
                ? folders.filter(
                      (folder) =>
                          typeof folder?.id === 'string' &&
                          typeof folder.name === 'string' &&
                          Array.isArray(folder.members)
                  )
                : [],
        }),
        [folders, looseOrder]
    )
    const arrangement = useMemo(() => mergeWithPresent(stored, present), [stored, present])
    const snapshot = (id: string): HogSnapshot | undefined => hogs?.[id] ?? archivedHogs[id]
    const needsCount = Object.values(hogs ?? {}).reduce(
        (total, entry) => total + sectionItems(hogContext(entry), 'needs').length,
        0
    )
    const homeArea = new URLSearchParams(location.search).get('area')
    const onNeeds = location.pathname.endsWith('/hogs') && (!homeArea || homeArea === 'needs')
    const saveArrangement = (next: Arrangement): void => {
        if (next !== arrangement) {
            const { loose, sections } = preserveUnavailable(next, stored, present)
            setFolders(sections)
            setLooseOrder(loose)
        }
    }
    const drop = (id: string, target: Drop): void => saveArrangement(apply(arrangement, id, target))
    const { listRef, cardRef, lineRef, lifted, listHandlers } = useSidebarDrag(arrangement, drop)
    const liftedHog = lifted?.kind === 'item' ? hogs?.[lifted.id]?.state.topic : undefined
    const liftedSection =
        lifted?.kind === 'section' ? arrangement.sections.find(({ id }) => id === lifted.id) : undefined

    const moveToSection = (hog: string, section: string | null): void => {
        const members = membersOf(arrangement, section)
        if (members) {
            drop(hog, { kind: 'item', section, index: members.length })
        }
    }
    const row = (entry: HogSnapshot, position?: { section: string | null; index: number }): JSX.Element => {
        const { topic } = entry.state
        const preview = previews[topic.id]
        const at = preview?.at ? new Date(preview.at) : null
        const timestamp = at
            ? at.toDateString() === new Date().toDateString()
                ? at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
                : at.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
            : ''
        const current = location.pathname.endsWith('/hogs/' + topic.id)
        const working = hogWorking(entry)
        const memberCount = position ? (membersOf(arrangement, position.section)?.length ?? 0) : 0
        return (
            <div
                key={topic.id}
                className="HogsSidebar__row"
                data-active={current}
                data-sidebar-hog={position ? topic.id : undefined}
                data-lifted={lifted?.kind === 'item' && lifted.id === topic.id ? true : undefined}
            >
                <Link to={hogUrl(topic.id)} aria-current={current ? 'page' : undefined}>
                    <span className="HogsSidebar__portrait">
                        <HogPortrait topic={topic} size={34} />
                        {sectionItems(hogContext(entry), 'needs').length > 0 && (
                            <span className="HogsSidebar__dot" title="Needs you" />
                        )}
                    </span>
                    <span>
                        <span className="HogsSidebar__rowTitle">
                            <strong>{topic.name}</strong>
                            {working ? (
                                <span className="HogsSidebar__working">Working</span>
                            ) : (
                                at && <time dateTime={at.toISOString()}>{timestamp}</time>
                            )}
                        </span>
                        <small>{preview?.text || topic.mission}</small>
                    </span>
                </Link>
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={<button type="button" className="HogsTool" aria-label={`Actions for ${topic.name}`} />}
                    >
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <DropdownMenuItem onClick={() => setSettings(topic.id)}>Hog settings</DropdownMenuItem>
                        <DropdownMenuItem
                            onClick={() =>
                                void copyToClipboard(
                                    new URL('/project/' + project + hogUrl(topic.id), window.location.origin).href
                                )
                            }
                        >
                            Copy link
                        </DropdownMenuItem>
                        {position && (
                            <>
                                <DropdownMenuSeparator />
                                <DropdownMenuItem
                                    disabled={position.index === 0}
                                    onClick={() =>
                                        drop(topic.id, { ...position, kind: 'item', index: position.index - 1 })
                                    }
                                >
                                    Move up
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                    disabled={position.index + 1 >= memberCount}
                                    onClick={() =>
                                        drop(topic.id, { ...position, kind: 'item', index: position.index + 2 })
                                    }
                                >
                                    Move down
                                </DropdownMenuItem>
                                <DropdownMenuSub>
                                    <DropdownMenuSubTrigger>Move to section</DropdownMenuSubTrigger>
                                    <DropdownMenuSubContent>
                                        <DropdownMenuItem
                                            disabled={position.section === null}
                                            onClick={() => moveToSection(topic.id, null)}
                                        >
                                            No section
                                        </DropdownMenuItem>
                                        {arrangement.sections.map((folder) => (
                                            <DropdownMenuItem
                                                key={folder.id}
                                                disabled={position.section === folder.id}
                                                onClick={() => moveToSection(topic.id, folder.id)}
                                            >
                                                {folder.name}
                                            </DropdownMenuItem>
                                        ))}
                                        <DropdownMenuSeparator />
                                        <DropdownMenuItem
                                            onClick={() => {
                                                setPendingMove(topic.id)
                                                setEditing('new')
                                                setFolderName('')
                                            }}
                                        >
                                            <IconPlus />
                                            New section…
                                        </DropdownMenuItem>
                                    </DropdownMenuSubContent>
                                </DropdownMenuSub>
                            </>
                        )}
                    </DropdownMenuContent>
                </DropdownMenu>
            </div>
        )
    }
    const rows = (members: string[], section: string | null): (JSX.Element | null)[] =>
        members.map((id, index) => {
            const entry = hogs?.[id]
            return entry ? row(entry, { section, index }) : null
        })

    const setCollapsed = (id: string, collapsed: boolean): void =>
        saveArrangement({
            ...arrangement,
            sections: arrangement.sections.map((section) => (section.id === id ? { ...section, collapsed } : section)),
        })
    const group = ({ id, name, members, collapsed = false }: SidebarSection): JSX.Element => (
        <details
            key={id}
            className="HogsSidebar__group"
            open={!collapsed}
            onToggle={(event) => {
                const open = event.currentTarget.open
                if (open === collapsed) {
                    setCollapsed(id, !open)
                }
            }}
        >
            <summary
                data-sidebar-section={id}
                data-lifted={lifted?.kind === 'section' && lifted.id === id ? true : undefined}
            >
                <IconFolder className="HogsSidebar__folderClosed" />
                <IconFolderOpen className="HogsSidebar__folderOpen" />
                <span>{name}</span>
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={
                            <button
                                className="HogsTool"
                                type="button"
                                aria-label={`Actions for ${name}`}
                                onClick={(e) => e.preventDefault()}
                            />
                        }
                    >
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <DropdownMenuItem
                            onClick={() => {
                                setEditing(id)
                                setFolderName(name)
                            }}
                        >
                            Rename section
                        </DropdownMenuItem>
                        <DropdownMenuItem
                            variant="destructive"
                            onClick={() => saveArrangement(ungroup(arrangement, id))}
                        >
                            Remove section
                        </DropdownMenuItem>
                    </DropdownMenuContent>
                </DropdownMenu>
                <IconChevronDown />
            </summary>
            {rows(members, id)}
        </details>
    )
    const results: { key: string; label: string; context: string; url: string }[] = []
    if (query.trim()) {
        const match = (s: string): boolean => s.toLowerCase().includes(query.trim().toLowerCase())
        const active = Object.values(hogs ?? {}).sort(
            (a, b) =>
                (previews[b.state.topic.id]?.at ?? '').localeCompare(previews[a.state.topic.id]?.at ?? '') ||
                a.state.topic.name.localeCompare(b.state.topic.name)
        )
        for (const entry of active) {
            const { topic } = entry.state
            if (match(topic.name) || match(topic.mission)) {
                results.push({ key: topic.id, label: topic.name, context: 'Hog', url: hogUrl(topic.id) })
            }
            for (const section of Object.keys(sections) as Exclude<HogSection, 'chat'>[]) {
                for (const item of sectionItems(hogContext(entry), section)) {
                    if (item.label && match(item.label)) {
                        results.push({
                            key: topic.id + section + item.id,
                            label: item.label,
                            context: topic.name + ' · ' + sections[section],
                            url: hogUrl(topic.id, section, item.id),
                        })
                    }
                }
            }
            for (const message of conversation(entry)) {
                if (match(message.text)) {
                    results.push({
                        key: topic.id + message.id,
                        label: message.text,
                        context: topic.name + ' · Chat',
                        url: hogUrl(topic.id, 'chat', message.id),
                    })
                }
            }
        }
    }
    const paneActions = useDocumentSlot('hogs-pane-actions')
    const tools = (
        <>
            <Button
                size="icon"
                className="HogsSidebar__bell text-muted-foreground"
                render={<LinkPrimitive to={urls.hogs() + '?area=needs'} />}
                aria-label={needsCount ? `Needs you, ${needsCount} waiting` : 'Needs you'}
                aria-current={onNeeds ? 'page' : undefined}
                tooltip="Needs you"
                data-attr="hogs-workspace"
            >
                <IconBell />
                {needsCount > 0 && <span className="HogsSidebar__count">{needsCount}</span>}
            </Button>
            <Button
                size="icon"
                className="text-muted-foreground"
                render={<LinkPrimitive to={urls.hogs() + '?area=new'} />}
                aria-label="New Hog"
                tooltip="New Hog"
            >
                <IconPlus />
            </Button>
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button
                            size="icon"
                            className="text-muted-foreground"
                            aria-label="More Hog actions"
                            tooltip="More"
                        />
                    }
                >
                    <IconEllipsis />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                    <DropdownMenuItem
                        onClick={() => {
                            setEditing('new')
                            setFolderName('')
                        }}
                    >
                        New section
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={() => router.actions.push(urls.hogs() + '?area=archived')}>
                        Archived Hogs
                        {Object.keys(archivedHogs).length > 0 && (
                            <span className="ml-auto text-muted">{Object.keys(archivedHogs).length}</span>
                        )}
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </>
    )
    return (
        <nav className="HogsSidebar" data-quill aria-label="Hogs">
            <div className="HogsSidebar__head">
                <label className="HogsSidebar__search">
                    <IconSearch />
                    <Input
                        ref={searchInput}
                        aria-label="Search Hogs and their work"
                        placeholder="Search"
                        value={query}
                        onChange={(e) => setQuery(e.target.value)}
                        onKeyDown={(e) => stepResults(e, null)}
                    />
                </label>
                {paneActions ? createPortal(tools, paneActions) : tools}
            </div>
            <div className="HogsSidebar__list" ref={listRef} {...listHandlers}>
                {query.trim() ? (
                    <div
                        className="HogsSidebar__results"
                        ref={resultList}
                        onKeyDown={(e) => stepResults(e, document.activeElement)}
                    >
                        {results.length ? (
                            results.slice(0, 60).map((result) => (
                                <Link key={result.key} to={result.url} onClick={() => setQuery('')}>
                                    <strong>{stripMarkdown(result.label)}</strong>
                                    <small>{result.context}</small>
                                </Link>
                            ))
                        ) : (
                            <p>No matches</p>
                        )}
                    </div>
                ) : (
                    <>
                        {!hogs && (error ? <HogLoadError project={project} /> : <HogRowsSkeleton count={8} />)}
                        {arrangement.loose.length > 0 && <div>{rows(arrangement.loose, null)}</div>}
                        {arrangement.sections.map(group)}
                    </>
                )}
                {lifted && <div ref={lineRef} aria-hidden hidden className="HogsSidebar__dropLine" />}
            </div>
            {lifted && (liftedHog || liftedSection) && (
                <div ref={cardRef} aria-hidden className="HogsSidebar__lifted">
                    {liftedHog ? <HogPortrait topic={liftedHog} size={34} /> : <IconFolder />}
                    <span>{liftedHog?.name ?? liftedSection?.name}</span>
                </div>
            )}
            {editing && (
                <Credenza
                    open
                    onOpenChange={(open) => {
                        if (!open) {
                            closeSectionDialog()
                        }
                    }}
                >
                    <CredenzaContent className="sm:max-w-115">
                        <CredenzaHeader>
                            <CredenzaTitle>{editing === 'new' ? 'New section' : 'Rename section'}</CredenzaTitle>
                        </CredenzaHeader>
                        <CredenzaBody>
                            <form
                                id="hogs-section-form"
                                onSubmit={(e) => {
                                    e.preventDefault()
                                    const name = folderName.trim()
                                    if (!name) {
                                        return
                                    }
                                    if (editing === 'new' && pendingMove) {
                                        saveArrangement({
                                            loose: arrangement.loose.filter((id) => id !== pendingMove),
                                            sections: [
                                                ...arrangement.sections.map((f) => ({
                                                    ...f,
                                                    members: f.members.filter((id) => id !== pendingMove),
                                                })),
                                                { id: crypto.randomUUID(), name, members: [pendingMove] },
                                            ],
                                        })
                                    } else {
                                        setFolders(
                                            editing === 'new'
                                                ? [...stored.sections, { id: crypto.randomUUID(), name, members: [] }]
                                                : stored.sections.map((f) => (f.id === editing ? { ...f, name } : f))
                                        )
                                    }
                                    closeSectionDialog()
                                }}
                            >
                                <Input
                                    required
                                    placeholder="Section name"
                                    aria-label="Section name"
                                    value={folderName}
                                    onChange={(e) => setFolderName(e.target.value)}
                                />
                            </form>
                        </CredenzaBody>
                        <CredenzaFooter>
                            <Button type="button" variant="outline" onClick={closeSectionDialog}>
                                Cancel
                            </Button>
                            <Button type="submit" form="hogs-section-form" variant="primary">
                                Save
                            </Button>
                        </CredenzaFooter>
                    </CredenzaContent>
                </Credenza>
            )}
            {settings && snapshot(settings) && (
                <HogSettings
                    snapshot={snapshot(settings)!}
                    project={project}
                    onClose={() => setSettings(undefined)}
                    onLeave={() => {
                        setSettings(undefined)
                        router.actions.push(urls.hogs())
                    }}
                />
            )}
        </nav>
    )
}

export default function HogsSidebar(): JSX.Element | null {
    const { currentTeamId } = useValues(teamLogic)
    const { user } = useValues(userLogic)
    return currentTeamId && user ? (
        <SidebarContents key={user.uuid + ':' + currentTeamId} user={user.uuid} project={currentTeamId} />
    ) : null
}
