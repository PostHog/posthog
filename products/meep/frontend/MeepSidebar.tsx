import './meepWorkspace.scss'
import './meepSidebar.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useMemo, useState } from 'react'

import { IconBell, IconChevronDown, IconEllipsis, IconFolder, IconPlus, IconSearch } from '@posthog/icons'
import { Button, Input } from '@posthog/quill'

import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { Link } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { HogPortrait } from './HogPortrait'
import { HogSection, hogContext, hogPreview, hogUrl, sectionItems, sections } from './hogSections'
import { HogSettings } from './HogSettings'
import { meepLogic } from './meepLogic'
import { HogSnapshot, conversation } from './replica'

interface Folder {
    id: string
    name: string
    members: string[]
}

function SidebarContents({ project, user }: { project: number; user: string }): JSX.Element {
    const { hogs, archivedHogs } = useValues(meepLogic({ project }))
    const { location } = useValues(router)
    const [folders, setFolders] = useLocalStorage<Folder[]>(`meep.folders.${user}.${project}`, [])
    const [query, setQuery] = useState('')
    const [editing, setEditing] = useState<string>()
    const [folderName, setFolderName] = useState('')
    const [selected, setSelected] = useState<string>()
    const [settings, setSettings] = useState<string>()
    const [dragged, setDragged] = useState<string>()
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
    const active = Object.values(hogs ?? {}).sort(
        (a, b) =>
            (previews[b.state.topic.id]?.at ?? '').localeCompare(previews[a.state.topic.id]?.at ?? '') ||
            a.state.topic.name.localeCompare(b.state.topic.name)
    )
    const snapshot = (id: string): HogSnapshot | undefined => hogs?.[id] ?? archivedHogs[id]
    const move = (hog: string, folder?: string): void =>
        setFolders((prev) =>
            prev.map((f) => ({
                ...f,
                members: [...f.members.filter((id) => id !== hog), ...(f.id === folder ? [hog] : [])],
            }))
        )
    const row = (entry: HogSnapshot): JSX.Element => {
        const { topic } = entry.state
        const preview = previews[topic.id]
        const at = preview?.at ? new Date(preview.at) : null
        const timestamp = at
            ? at.toDateString() === new Date().toDateString()
                ? at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })
                : at.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
            : ''
        const current = location.pathname.endsWith('/hogs/' + topic.id)
        return (
            <div
                key={topic.id}
                className="MeepSidebar__row"
                data-active={current}
                draggable
                onDragStart={() => setDragged(topic.id)}
                onDragEnd={() => setDragged(undefined)}
            >
                <Link to={hogUrl(topic.id)} aria-current={current ? 'page' : undefined}>
                    <span className="MeepSidebar__portrait">
                        <HogPortrait topic={topic} size={34} />
                        {sectionItems(hogContext(entry), 'needs').length > 0 && (
                            <span className="MeepSidebar__dot" title="Needs you" />
                        )}
                    </span>
                    <span>
                        <span className="MeepSidebar__rowTitle">
                            <strong>{topic.name}</strong>
                            {at && <time dateTime={at.toISOString()}>{timestamp}</time>}
                        </span>
                        <small>{preview?.text || topic.mission}</small>
                    </span>
                </Link>
                <button
                    type="button"
                    className="MeepTool"
                    title="Hog actions"
                    aria-label={`Actions for ${topic.name}`}
                    onClick={() => setSelected(topic.id)}
                >
                    <IconEllipsis />
                </button>
            </div>
        )
    }
    const group = (id: string | undefined, label: string, entries: HogSnapshot[]): JSX.Element => (
        <div
            key={id ?? 'hogs'}
            className="MeepSidebar__group"
            onDragOver={(e) => e.preventDefault()}
            onDrop={(e) => {
                e.preventDefault()
                if (dragged) {
                    move(dragged, id)
                }
                setDragged(undefined)
            }}
        >
            <details open>
                <summary>
                    <IconFolder />
                    <span>{label}</span>
                    {id && (
                        <button
                            className="MeepTool"
                            type="button"
                            aria-label={`Edit ${label}`}
                            onClick={(e) => {
                                e.preventDefault()
                                setEditing(id)
                                setFolderName(label)
                            }}
                        >
                            <IconEllipsis />
                        </button>
                    )}
                    <IconChevronDown />
                </summary>
                {entries.map(row)}
            </details>
        </div>
    )
    const results: { key: string; label: string; context: string; url: string }[] = []
    if (query.trim()) {
        const match = (s: string): boolean => s.toLowerCase().includes(query.trim().toLowerCase())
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
    return (
        <nav className="MeepSidebar" data-quill aria-label="Meep">
            <div className="MeepSidebar__head">
                <label className="MeepSidebar__search">
                    <IconSearch />
                    <Input
                        aria-label="Search Hogs and their work"
                        placeholder="Search"
                        value={query}
                        onChange={(e) => setQuery(e.target.value)}
                    />
                </label>

                <Link to={urls.meep() + '?area=new'} title="New Hog" aria-label="New Hog" className="MeepTool">
                    <IconPlus />
                </Link>
            </div>
            {query.trim() ? (
                <div className="MeepSidebar__results">
                    {results.length ? (
                        results.slice(0, 60).map((result) => (
                            <Link key={result.key} to={result.url} onClick={() => setQuery('')}>
                                <strong>{result.label}</strong>
                                <small>{result.context}</small>
                            </Link>
                        ))
                    ) : (
                        <p>No matches</p>
                    )}
                </div>
            ) : (
                <>
                    <Link className="MeepSidebar__needs" to={urls.meep()} data-attr="meep-workspace">
                        <IconBell />
                        Needs you
                    </Link>
                    {folders.map((f) =>
                        group(
                            f.id,
                            f.name,
                            active.filter((s) => f.members.includes(s.state.topic.id))
                        )
                    )}
                    {group(
                        undefined,
                        'Hogs',
                        active.filter((s) => !folders.some((f) => f.members.includes(s.state.topic.id)))
                    )}
                    <button
                        className="MeepSidebar__new"
                        onClick={() => {
                            setEditing('new')
                            setFolderName('')
                        }}
                    >
                        <IconPlus />
                        New section
                    </button>
                    {Object.keys(archivedHogs).length > 0 && (
                        <details>
                            <summary>Archived</summary>
                            {Object.values(archivedHogs).map(row)}
                        </details>
                    )}
                </>
            )}
            {editing && (
                <LemonModal
                    isOpen
                    title={editing === 'new' ? 'New section' : 'Edit section'}
                    onClose={() => setEditing(undefined)}
                >
                    <form
                        onSubmit={(e) => {
                            e.preventDefault()
                            const name = folderName.trim()
                            if (!name) {
                                return
                            }
                            setFolders((prev) =>
                                editing === 'new'
                                    ? [...prev, { id: crypto.randomUUID(), name, members: [] }]
                                    : prev.map((f) => (f.id === editing ? { ...f, name } : f))
                            )
                            setEditing(undefined)
                        }}
                    >
                        <Input
                            required
                            aria-label="Section name"
                            value={folderName}
                            onChange={(e) => setFolderName(e.target.value)}
                        />
                        <div className="MeepActions">
                            {editing !== 'new' && (
                                <Button
                                    type="button"
                                    onClick={() => {
                                        setFolders((prev) => prev.filter((f) => f.id !== editing))
                                        setEditing(undefined)
                                    }}
                                >
                                    Remove section
                                </Button>
                            )}
                            <Button type="submit" variant="primary">
                                Save
                            </Button>
                        </div>
                    </form>
                </LemonModal>
            )}
            {selected && snapshot(selected) && (
                <LemonModal isOpen title={snapshot(selected)!.state.topic.name} onClose={() => setSelected(undefined)}>
                    <div className="MeepSection">
                        <Button
                            onClick={() => {
                                setSettings(selected)
                                setSelected(undefined)
                            }}
                        >
                            Hog settings
                        </Button>
                        <Button
                            onClick={async () => {
                                await copyToClipboard(
                                    new URL('/project/' + project + hogUrl(selected), window.location.origin).href
                                )
                                setSelected(undefined)
                            }}
                        >
                            Copy link
                        </Button>
                        <label>
                            Move to section
                            <select
                                className="MeepSelect"
                                value={folders.find((f) => f.members.includes(selected))?.id ?? ''}
                                onChange={(e) => {
                                    move(selected, e.target.value)
                                    setSelected(undefined)
                                }}
                            >
                                <option value="">Hogs</option>
                                {folders.map((f) => (
                                    <option key={f.id} value={f.id}>
                                        {f.name}
                                    </option>
                                ))}
                            </select>
                        </label>
                    </div>
                </LemonModal>
            )}
            {settings && snapshot(settings) && (
                <HogSettings
                    snapshot={snapshot(settings)!}
                    project={project}
                    onClose={() => setSettings(undefined)}
                    onLeave={() => {
                        setSettings(undefined)
                        router.actions.push(urls.meep())
                    }}
                />
            )}
        </nav>
    )
}

export default function MeepSidebar(): JSX.Element | null {
    const { currentTeamId } = useValues(teamLogic)
    const { user } = useValues(userLogic)
    return currentTeamId && user ? (
        <SidebarContents key={user.uuid + ':' + currentTeamId} user={user.uuid} project={currentTeamId} />
    ) : null
}
