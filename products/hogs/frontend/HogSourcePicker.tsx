import './hogsWorkspace.scss'
import './hogResources.scss'

import { useValues } from 'kea'
import { useCallback, useState } from 'react'

import { Button } from '@posthog/quill'

import api from 'lib/api'
import { useDebouncedValue } from 'lib/hooks/useDebouncedValue'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { getUsersIntegrationsListUrl, usersIntegrationsGithubReposRetrieve } from '~/generated/core/api'
import type { UserGitHubIntegrationListResponseApi } from '~/generated/core/api.schemas'

import { mcpServerInstallationsToolsPartialUpdate } from 'products/mcp_store/frontend/generated/api'

import { hogsLogic } from './hogsLogic'
import { HogSourceIcon } from './HogSourceIcon'
import { Watch, Source, sourceMatches } from './hogSourceTypes'
import { replicaUrl } from './replica'
import { useHogCommand } from './useHogCommand'
import { useHogsResource } from './useHogsResource'

interface SourceGroup {
    key: string
    title: string
    description: string
    connection?: string
    installation?: string
}
async function repositories(signal: AbortSignal): Promise<Source[]> {
    const accounts = await api.get<UserGitHubIntegrationListResponseApi>(
        getUsersIntegrationsListUrl('@me', { kind: 'github' }),
        { signal }
    )
    const names = new Set<string>()
    for (const account of accounts.results.filter(
        (a) => a.installation_status === 'connected' && !a.needs_reauthorization
    )) {
        let offset = 0
        while (true) {
            const page = await usersIntegrationsGithubReposRetrieve(
                '@me',
                account.installation_id,
                { compact: true, limit: 500, offset },
                { signal }
            )
            page.repositories.forEach((repo) => names.add(repo.full_name))
            if (page.next_offset == null || page.next_offset <= offset) {
                break
            }
            offset = page.next_offset
        }
    }
    return [...names].sort().map((name) => ({ connection: 'github', kind: 'repository', key: name, label: name }))
}

export function HogSourcePicker({
    project,
    hog,
    watches,
    onClose,
}: {
    project: number
    hog: string
    watches: Watch[]
    onClose: () => void
}): JSX.Element {
    const { hogs } = useValues(hogsLogic({ project }))
    const { run, busy, error } = useHogCommand(project, hog)
    const [group, setGroup] = useState('')
    const [search, setSearch] = useState('')
    const [expanded, setExpanded] = useState(false)
    const [asked, setAsked] = useState(false)
    const [allowing, setAllowing] = useState(false)
    const [approvalError, setApprovalError] = useState('')
    const query = useDebouncedValue(search.trim(), 250)
    const base = replicaUrl(project) + '/sources'
    const groups = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<SourceGroup[]> => {
                const [providers, servers] = await Promise.all([
                    api.get<{ id: number; name: string; provider: string }[]>(base + '/providers/', { signal }),
                    api.get<{ host: string; name: string; installation_id: string }[]>(base + '/servers/', { signal }),
                ])
                return [
                    ...providers.map((p) => ({
                        key: 'providers/' + p.id,
                        connection: p.provider,
                        title: p.name,
                        description:
                            p.provider === 'slack' ? 'Public channels' : p.provider === 'linear' ? 'Teams' : 'Projects',
                    })),
                    ...servers.map((s) => ({
                        key: 'servers/' + s.host,
                        title: s.name,
                        description: 'Search ' + s.name,
                        installation: s.installation_id,
                    })),
                ]
            },
            [base]
        )
    )
    const options: SourceGroup[] = [
        {
            key: 'posthog',
            title: 'PostHog',
            description: 'Dashboards, insights, flags, experiments, cohorts and surveys',
        },
        { key: 'github', title: 'GitHub', description: 'Repositories' },
        ...(groups.value ?? []),
        { key: 'topic', title: 'Another Hog', description: 'Let this Hog read from another Hog' },
    ]
    const remoteQuery = group === 'posthog' || group.startsWith('servers/') ? query : ''
    const found = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<{ items: Source[]; detail?: string; approvalTool?: string }> => {
                if (!group || group === 'topic' || group === 'agent') {
                    return { items: [] }
                }
                if (group === 'github') {
                    return { items: await repositories(signal) }
                }
                if (group === 'posthog' && !remoteQuery) {
                    return { items: [] }
                }
                const path = base + '/' + group + '/?q=' + encodeURIComponent(remoteQuery)
                if (group.startsWith('servers/')) {
                    const response = await api.get<{ items: Source[]; status: string; detail: string; tool?: string }>(
                        path,
                        {
                            signal,
                        }
                    )
                    return {
                        items: response.items,
                        approvalTool: response.status === 'needs_approval' ? response.tool : undefined,
                        detail:
                            response.status === 'ok'
                                ? undefined
                                : response.detail ||
                                  'Open MCP server settings to review tool access, or ask the agent to find this source.',
                    }
                }
                return { items: await api.get<Source[]>(path, { signal }) }
            },
            [group, remoteQuery, base]
        )
    )
    const currentGroup = options.find((option) => option.key === group)
    const candidates =
        group === 'topic'
            ? Object.values(hogs ?? {})
                  .map((snapshot) => snapshot.state.topic)
                  .filter((t) => t.id !== hog)
                  .map((t) => ({ connection: 'topic', key: t.id, label: t.name, kind: 'topic', detail: '' }))
            : found.value?.items
    const filtered = candidates?.filter(
        (s) => (s.label + ' ' + (s.detail ?? '')).toLowerCase().includes(search.trim().toLowerCase()) || !!remoteQuery
    )
    return (
        <section className="HogsSources HogsSection">
            <div className="flex justify-between gap-2">
                <h3>{group ? (currentGroup?.title ?? 'Ask the agent') : 'What do you want to link?'}</h3>
                <Button
                    onClick={() => {
                        if (group) {
                            setGroup('')
                            setSearch('')
                            setAsked(false)
                        } else {
                            onClose()
                        }
                    }}
                >
                    {group ? 'Back' : 'Done'}
                </Button>
            </div>
            {!group ? (
                <>
                    {[
                        { label: '', items: options.filter((o) => o.key === 'posthog') },
                        {
                            label: 'From your connected apps',
                            items: options.filter((o) => !['posthog', 'topic'].includes(o.key)),
                        },
                        { label: 'From other places', items: options.filter((o) => o.key === 'topic') },
                    ].map(({ label, items }) => (
                        <div key={label}>
                            {label && <h3>{label}</h3>}
                            <div className="HogsSourceGroup">
                                {items.map((o) => (
                                    <button
                                        type="button"
                                        className="HogsSourceRow"
                                        key={o.key}
                                        onClick={() => {
                                            setExpanded(false)
                                            setGroup(o.key)
                                            setApprovalError('')
                                        }}
                                    >
                                        <HogSourceIcon connection={o.connection ?? o.key} />
                                        <span>
                                            <strong>{o.title}</strong>
                                            <small className="block text-muted">{o.description}</small>
                                        </span>
                                        <span aria-hidden>›</span>
                                    </button>
                                ))}
                                {items[0]?.key === 'github' && (
                                    <Link
                                        className="HogsSourceRow"
                                        to={urls.settings('mcp-servers', 'mcp-servers-manage')}
                                    >
                                        <HogSourceIcon connection="app" />
                                        <span>
                                            <strong>Connect an app</strong>
                                            <small className="block text-muted">
                                                Manage the apps this Hog can search in MCP server settings
                                            </small>
                                        </span>
                                        <span aria-hidden>›</span>
                                    </Link>
                                )}
                                {items[0]?.key === 'topic' && (
                                    <button className="HogsSourceRow" type="button" onClick={() => setGroup('agent')}>
                                        <HogSourceIcon connection="topic" />
                                        <span>
                                            <strong>Ask the agent</strong>
                                            <small className="block text-muted">
                                                Find another source, such as a Notion page or a Sentry project
                                            </small>
                                        </span>
                                        <span aria-hidden>›</span>
                                    </button>
                                )}
                            </div>
                        </div>
                    ))}
                    {groups.error && (
                        <p role="alert">
                            {groups.error} <Button onClick={groups.retry}>Retry connected apps</Button>
                        </p>
                    )}
                </>
            ) : (
                <>
                    <label>
                        {group === 'agent' ? 'Describe the source' : 'Search'}
                        <input
                            autoFocus
                            value={search}
                            onKeyDown={(e) => {
                                if (e.key === 'Escape') {
                                    e.preventDefault()
                                    setGroup('')
                                    setSearch('')
                                    setAsked(false)
                                }
                            }}
                            maxLength={group === 'agent' ? 4000 : 200}
                            className="mt-1 block w-full rounded border bg-surface-primary p-2"
                            onChange={(e) => {
                                setAsked(false)
                                setSearch(e.target.value)
                            }}
                        />
                    </label>
                    {group === 'agent' || group.startsWith('servers/') ? (
                        <div>
                            {found.value?.approvalTool && currentGroup?.installation && (
                                <div className="mb-3 rounded-lg border p-3">
                                    <strong>Allow this Hog to search {currentGroup.title}</strong>
                                    <p>
                                        Allow the {found.value.approvalTool} tool to search as you type. You can change
                                        this in MCP server settings.
                                    </p>
                                    <Button
                                        disabled={allowing}
                                        onClick={async () => {
                                            const tool = found.value?.approvalTool
                                            if (!tool || !currentGroup.installation) {
                                                return
                                            }
                                            setAllowing(true)
                                            setApprovalError('')
                                            try {
                                                await mcpServerInstallationsToolsPartialUpdate(
                                                    String(project),
                                                    currentGroup.installation,
                                                    encodeURIComponent(tool),
                                                    { approval_state: 'approved' }
                                                )
                                                found.retry()
                                            } catch (cause) {
                                                setApprovalError(
                                                    cause instanceof Error
                                                        ? cause.message
                                                        : 'Could not allow search. Try again.'
                                                )
                                            } finally {
                                                setAllowing(false)
                                            }
                                        }}
                                    >
                                        {allowing ? 'Allowing…' : 'Allow search'}
                                    </Button>
                                    {approvalError && <p role="alert">{approvalError}</p>}
                                </div>
                            )}
                            {found.value?.detail && !found.value.approvalTool && (
                                <p>
                                    {found.value.detail}{' '}
                                    <Link to={urls.settings('mcp-servers', 'mcp-servers-manage')}>
                                        MCP server settings
                                    </Link>
                                </p>
                            )}
                            <Button
                                disabled={!search.trim() || busy || asked}
                                onClick={async () => {
                                    if (
                                        await run({
                                            kind: 'Chat',
                                            text: 'Link this source to the Hog: ' + search.trim(),
                                            message_id: crypto.randomUUID(),
                                            task_id: crypto.randomUUID(),
                                        })
                                    ) {
                                        setAsked(true)
                                    }
                                }}
                            >
                                {asked ? 'Sent to chat' : 'Ask the agent'}
                            </Button>
                        </div>
                    ) : null}
                    {group === 'github' && (
                        <Link to={urls.settings('user-personal-integrations', 'personal-integrations-github')}>
                            Manage GitHub connections
                        </Link>
                    )}
                    {group !== 'agent' &&
                        (found.error ? (
                            <p role="alert">
                                {found.error} <Button onClick={found.retry}>Retry</Button>
                            </p>
                        ) : !filtered ? (
                            <p role="status">Loading sources…</p>
                        ) : !filtered.length ? (
                            <p>
                                {group === 'posthog' && !search.trim()
                                    ? 'Type a name to search PostHog.'
                                    : 'No matching sources.'}
                            </p>
                        ) : (
                            <div className="HogsSourceGroup">
                                {(expanded || group === 'posthog' ? filtered : filtered.slice(0, 50)).map((s) => {
                                    const { linked, reference } = sourceMatches(watches, s)
                                    return (
                                        <button
                                            type="button"
                                            className="HogsSourceRow"
                                            key={[s.connection, s.kind, s.key].join('/')}
                                            disabled={busy}
                                            aria-pressed={!!linked}
                                            onClick={async () => {
                                                if (linked) {
                                                    await run({
                                                        kind: 'RemoveContextSource',
                                                        source: reference?.id ?? linked.id,
                                                    })
                                                    return
                                                }
                                                const added = await run({
                                                    kind: 'AddContextSource',
                                                    by_agent: false,
                                                    source: {
                                                        connection: s.connection,
                                                        kind: s.kind,
                                                        key: s.key,
                                                        label: s.label,
                                                        id: crypto.randomUUID(),
                                                    },
                                                })
                                                if (added && reference) {
                                                    await run({ kind: 'RemoveContextSource', source: reference.id })
                                                }
                                            }}
                                        >
                                            <HogSourceIcon connection={s.connection} />
                                            <span>
                                                <strong>{s.label}</strong>
                                                <small className="block text-muted">{s.detail || s.kind}</small>
                                            </span>
                                            <span>
                                                {reference
                                                    ? linked
                                                        ? 'Remove old reference'
                                                        : 'Link repository'
                                                    : linked
                                                      ? 'Linked'
                                                      : 'Link'}
                                            </span>
                                        </button>
                                    )
                                })}
                                {!expanded && group !== 'posthog' && filtered.length > 50 && (
                                    <Button onClick={() => setExpanded(true)}>Show {filtered.length - 50} more</Button>
                                )}
                            </div>
                        ))}
                </>
            )}
            {error && <p role="alert">{error}</p>}
        </section>
    )
}
