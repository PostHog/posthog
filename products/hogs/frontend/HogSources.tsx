import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronDown, IconPlus, IconSearch, IconTrash } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { useDebouncedValue } from 'lib/hooks/useDebouncedValue'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { HogFloat } from './HogFloat'
import { hogContext } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogSourceIcon } from './HogSourceIcon'
import { HogSourceResults } from './HogSourceResults'
import { Watch, sourceKindLabel, sourceServiceLabel } from './hogSourceTypes'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'
import { fixedScopes, hogsScope, useSourceScopes } from './useSourceScopes'

const entities: Record<string, string> = {
    dashboard: 'dashboard',
    insight: 'insights',
    flag: 'feature_flags',
    experiment: 'experiments',
    cohort: 'cohorts',
    survey: 'surveys',
    notebook: 'notebooks',
    action: 'data-management/actions',
    event: 'data-management/events',
}

const order = ['posthog', 'github', 'topic']
const GROUP_LIMIT = 8

function sourceTarget(watch: Watch, project: number): { to: string; external: boolean } | null {
    if (watch.connection === 'github') {
        return { to: 'https://github.com/' + watch.key.split('/').map(encodeURIComponent).join('/'), external: true }
    }
    if (watch.connection === 'posthog' && entities[watch.kind]) {
        return {
            to: '/project/' + project + '/' + entities[watch.kind] + '/' + encodeURIComponent(watch.key),
            external: false,
        }
    }
    if (watch.connection === 'topic') {
        return { to: urls.hogsHog(watch.key), external: false }
    }
    return null
}

function rank(connection: string): number {
    const index = order.indexOf(connection)
    return index === -1 ? order.length : index
}

function SourceRow({
    watch,
    project,
    selected,
    busy,
    onUnlink,
}: {
    watch: Watch
    project: number
    selected: boolean
    busy: boolean
    onUnlink: () => void
}): JSX.Element {
    const target = sourceTarget(watch, project)
    const body = (
        <>
            <HogSourceIcon connection={watch.connection} />
            <span className="HogsKnowledgeRow__body">
                <span className="HogsKnowledgeRow__text">{watch.label}</span>
                <span className="HogsKnowledgeRow__meta">{sourceKindLabel(watch)}</span>
            </span>
        </>
    )
    return (
        <div
            id={`hogs-source-${watch.id}`}
            className="HogsListRow"
            data-compact=""
            data-selected={selected ? '' : undefined}
        >
            <div className="HogsListRow__head">
                {target ? (
                    <Link
                        className="HogsListRow__main"
                        to={target.to}
                        target={target.external ? '_blank' : undefined}
                        data-attr="hogs-source-open"
                    >
                        {body}
                    </Link>
                ) : (
                    <div className="HogsListRow__main">{body}</div>
                )}
                <Button
                    size="icon-sm"
                    variant="link-muted"
                    aria-label={`Unlink ${watch.label}`}
                    tooltip="Unlink source"
                    data-attr="hogs-source-unlink"
                    disabled={busy}
                    onClick={onUnlink}
                >
                    <IconTrash />
                </Button>
            </div>
        </div>
    )
}

export function HogSources({
    project,
    hog,
    item,
}: {
    project: number
    hog: string
    item?: string
    onItem?: (id: string | null) => void
}): JSX.Element {
    const { hogs } = useValues(hogsLogic({ project }))
    const snapshot = hogs?.[hog]
    const context = snapshot && hogContext(snapshot)
    const watches = (context?.topic.context_sources ?? []) as Watch[]
    const { run, busy, error } = useHogCommand(project, hog)
    const header = useHogHeaderActions()
    const connected = useSourceScopes(project)
    const [search, setSearch] = useState('')
    const [scope, setScope] = useState('all')
    const [open, setOpen] = useState<Set<string>>(new Set())
    const query = useDebouncedValue(search.trim(), 250)
    const scopes = [...fixedScopes, ...(connected.value ?? []), hogsScope]
    const current = scopes.find((s) => s.key === scope)
    const matching = watches.filter(
        (w) =>
            (scope === 'all' || w.connection === current?.connection) &&
            (!search.trim() || w.label.toLowerCase().includes(search.trim().toLowerCase()))
    )
    const groups = [...new Set(matching.map((w) => w.connection))].sort(
        (a, b) =>
            rank(a) - rank(b) ||
            sourceServiceLabel({ connection: a }).localeCompare(sourceServiceLabel({ connection: b }))
    )
    const adding = !!query || scope !== 'all'
    const linkedGroups = adding
        ? [{ key: 'linked', title: 'Linked', rows: matching }]
        : groups.map((connection) => ({
              key: connection,
              title: sourceServiceLabel({ connection }),
              rows: matching.filter((w) => w.connection === connection),
          }))
    const counts = (connection: string): number => watches.filter((w) => w.connection === connection).length

    useEffect(() => {
        if (item) {
            document.getElementById(`hogs-source-${item}`)?.scrollIntoView({ block: 'nearest' })
        }
    }, [item])

    return (
        <div className="HogsSection HogsKnowledge" data-section="sources">
            {header &&
                createPortal(
                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={<Button size="sm" variant="outline" data-attr="hogs-source-connections" />}
                        >
                            Connections
                            <IconChevronDown />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                            <DropdownMenuItem
                                data-attr="hogs-source-connect-app"
                                onClick={() => router.actions.push(urls.settings('mcp-servers', 'mcp-servers-manage'))}
                            >
                                Connect an app
                            </DropdownMenuItem>
                            <DropdownMenuItem
                                data-attr="hogs-source-manage-github"
                                onClick={() =>
                                    router.actions.push(
                                        urls.settings('user-personal-integrations', 'personal-integrations-github')
                                    )
                                }
                            >
                                Manage GitHub
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>,
                    header
                )}
            <p className="HogsSectionIntro">What the agent reads when it works on this Hog.</p>
            <div className="HogsSourceSearch">
                <InputGroup>
                    <InputGroupAddon align="inline-start">
                        <IconSearch />
                    </InputGroupAddon>
                    <InputGroupInput
                        id="hogs-source-search"
                        type="search"
                        aria-label="Search or add sources"
                        placeholder={
                            scope.startsWith('servers/')
                                ? `Search ${current?.title ?? ''}`
                                : 'Search or add dashboards, flags, repositories…'
                        }
                        maxLength={200}
                        value={search}
                        data-attr="hogs-source-search"
                        onChange={(e) => setSearch(e.target.value)}
                        onKeyDown={(e) => {
                            if (e.key === 'Escape') {
                                setSearch('')
                                setScope('all')
                            }
                        }}
                    />
                </InputGroup>
                <ToggleGroup
                    size="sm"
                    className="HogsSourceSearch__scopes"
                    value={[scope]}
                    onValueChange={(next: string[]) => setScope(next[0] ?? 'all')}
                >
                    <ToggleGroupItem value="all" data-attr="hogs-source-scope">
                        All{watches.length > 0 && <span className="HogsSourceSearch__count">{watches.length}</span>}
                    </ToggleGroupItem>
                    {scopes.map((s) => (
                        <ToggleGroupItem key={s.key} value={s.key} data-attr="hogs-source-scope">
                            <HogSourceIcon connection={s.connection} />
                            {s.title}
                            {counts(s.connection) > 0 && (
                                <span className="HogsSourceSearch__count">{counts(s.connection)}</span>
                            )}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            </div>
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {!watches.length && !adding ? (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>No sources yet</h3>
                    <p>Add the dashboards, flags, repositories and services the agent should read.</p>
                    <Button
                        variant="outline"
                        data-attr="hogs-source-add"
                        onClick={() => document.getElementById('hogs-source-search')?.focus()}
                    >
                        <IconPlus />
                        Add a source
                    </Button>
                </div>
            ) : (
                matching.length > 0 &&
                linkedGroups.map(({ key, title, rows }) => {
                    const expanded = open.has(key) || !!search.trim() || rows.length <= GROUP_LIMIT + 2
                    return (
                        <section key={key}>
                            {(linkedGroups.length > 1 || adding) && (
                                <h3 className="HogsKnowledgeLabel">
                                    {title} · {rows.length}
                                </h3>
                            )}
                            <div className="HogsKnowledgeList">
                                {(expanded ? rows : rows.slice(0, GROUP_LIMIT)).map((watch) => (
                                    <SourceRow
                                        key={watch.id}
                                        watch={watch}
                                        project={project}
                                        selected={item === watch.id || item === watch.key}
                                        busy={busy}
                                        onUnlink={() => void run({ kind: 'RemoveContextSource', source: watch.id })}
                                    />
                                ))}
                            </div>
                            {!expanded && (
                                <Button
                                    size="sm"
                                    variant="link-muted"
                                    className="HogsInlineAction"
                                    data-attr="hogs-source-show-all"
                                    onClick={() => setOpen((prev) => new Set(prev).add(key))}
                                >
                                    Show all {rows.length}
                                </Button>
                            )}
                        </section>
                    )
                })
            )}
            {adding && (
                <HogSourceResults
                    key={scope}
                    project={project}
                    hog={hog}
                    watches={watches}
                    query={query}
                    scope={scope}
                    scopes={connected.value ?? []}
                    onScope={setScope}
                />
            )}
        </div>
    )
}
