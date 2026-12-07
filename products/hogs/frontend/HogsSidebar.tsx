import './hogsWorkspace.scss'
import './hogsSidebar.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { KeyboardEvent, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconBell, IconChevronRight, IconEllipsis, IconFolder, IconPlus, IconSearch } from '@posthog/icons'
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

import type { HogSnapshotApi } from './generated/api.schemas'
import { HogLoadError } from './HogLoadError'
import { HogPortrait } from './HogPortrait'
import { HogRowsSkeleton } from './HogRowsSkeleton'
import { HogSearchMatch } from './HogSearchMatch'
import { hogUrl } from './hogSections'
import { HogSettings } from './HogSettings'
import { hogsLogic } from './hogsLogic'
import { HogStatusPortrait } from './HogStatusPortrait'
import {
    Arrangement,
    Drop,
    SidebarSection,
    apply,
    membersOf,
    mergeWithPresent,
    preserveUnavailable,
    ungroup,
} from './sidebarArrangement'
import { useDocumentSlot } from './useHogHeaderActions'
import { useSidebarDrag } from './useSidebarDrag'

function SidebarContents({ project, user }: { project: number; user: string }): JSX.Element {
    const { hogs, archivedHogs, error, previews, sortedHogIds, needsTotal, searchEntries } = useValues(
        hogsLogic({ project })
    )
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
    const present = sortedHogIds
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
    const snapshot = (id: string): HogSnapshotApi | undefined => hogs?.[id] ?? archivedHogs[id]
    const needsCount = needsTotal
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

    const showLifted = !!lifted && (!!liftedHog || !!liftedSection)
    const settingsSnapshot = settings ? snapshot(settings) : undefined
    const archivedCount = Object.keys(archivedHogs).length

    const moveToSection = (hog: string, section: string | null): void => {
        const members = membersOf(arrangement, section)
        if (members) {
            drop(hog, { kind: 'item', section, index: members.length })
        }
    }
    const row = (entry: HogSnapshotApi, position?: { section: string | null; index: number }): JSX.Element => {
        const { topic } = entry.state
        const preview = previews[topic.id]
        const at = preview?.at ? new Date(preview.at) : null
        const timestamp = at
            ? at.toDateString() === new Date().toDateString()
                ? at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
                : at.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
            : ''
        const current = location.pathname.endsWith('/hogs/' + topic.id)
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
                        <HogStatusPortrait project={project} snapshot={entry} size={34} />
                    </span>
                    <span>
                        <span className="HogsSidebar__rowTitle">
                            <strong>{topic.name}</strong>
                            {at && <time dateTime={at.toISOString()}>{timestamp}</time>}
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
    const group = ({ id, name, members, collapsed = false }: SidebarSection, index: number): JSX.Element => (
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
                <IconChevronRight className="HogsSidebar__chevron" />
                <span>
                    {name} <small>{members.filter((member) => hogs?.[member]).length}</small>
                </span>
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
                            disabled={index === 0}
                            onClick={() => drop(id, { kind: 'section', index: index - 1 })}
                        >
                            Move up
                        </DropdownMenuItem>
                        <DropdownMenuItem
                            disabled={index === arrangement.sections.length - 1}
                            onClick={() => drop(id, { kind: 'section', index: index + 2 })}
                        >
                            Move down
                        </DropdownMenuItem>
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
            </summary>
            {rows(members, id)}
        </details>
    )
    const search = query.trim().toLowerCase()
    const results = useMemo(
        () =>
            search
                ? searchEntries.filter((entry) => entry.texts.some((text) => text.toLowerCase().includes(search)))
                : [],
        [search, searchEntries]
    )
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
                        {archivedCount > 0 && <span className="ml-auto text-muted">{archivedCount}</span>}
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
                            results.slice(0, 60).map((result) => {
                                const owner = hogs?.[result.hog]?.state.topic
                                return (
                                    <div key={result.key} className="HogsSidebar__row">
                                        <Link to={result.url} onClick={() => setQuery('')}>
                                            {owner && (
                                                <span className="HogsSidebar__portrait">
                                                    <HogPortrait topic={owner} size={34} />
                                                </span>
                                            )}
                                            <span>
                                                <strong>
                                                    <HogSearchMatch
                                                        text={stripMarkdown(result.label)}
                                                        query={query.trim()}
                                                    />
                                                </strong>
                                                <small>{result.context}</small>
                                            </span>
                                        </Link>
                                    </div>
                                )
                            })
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
            {showLifted && (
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
            {settingsSnapshot && (
                <HogSettings
                    snapshot={settingsSnapshot}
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
