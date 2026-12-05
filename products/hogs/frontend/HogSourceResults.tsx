import './hogKnowledge.scss'

import { useValues } from 'kea'
import { useCallback, useState } from 'react'

import { IconCheck } from '@posthog/icons'
import { Button, Item, ItemActions, ItemContent, ItemDescription, ItemTitle, Spinner } from '@posthog/quill'

import api from 'lib/api'
import { Link } from 'lib/lemon-ui/Link'

import { getUsersIntegrationsListUrl, usersIntegrationsGithubReposRetrieve } from '~/generated/core/api'
import type { UserGitHubIntegrationListResponseApi } from '~/generated/core/api.schemas'

import { mcpServerInstallationsToolsPartialUpdate } from 'products/mcp_store/frontend/generated/api'

import { hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogSourceIcon } from './HogSourceIcon'
import { Source, Watch, sourceKindLabel, sourceMatches } from './hogSourceTypes'
import { failureMessage, replicaUrl } from './replica'
import { useHogCommand } from './useHogCommand'
import { type HogsResource, useHogsResource } from './useHogsResource'
import { type SourceScope, fixedScopes, hogsScope } from './useSourceScopes'

interface Found {
    items: Source[]
    detail?: string
    approvalTool?: string
}

const POSTHOG_KINDS = 'dashboard,insight,flag,experiment,cohort,survey,notebook'
const ALL_LIMIT = 5
const LIST_LIMIT = 50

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

function loading<T>(resource: HogsResource<T>): boolean {
    return resource.value === undefined && !resource.error
}

function matches(source: Source, query: string): boolean {
    return !query || (source.label + ' ' + (source.detail ?? '')).toLowerCase().includes(query.toLowerCase())
}

function sourceId(source: Source): string {
    return [source.connection, source.kind, source.key].join('/')
}

export function HogSourceResults({
    project,
    hog,
    watches,
    query,
    scope,
    scopes,
    onScope,
}: {
    project: number
    hog: string
    watches: Watch[]
    query: string
    scope: string
    scopes: SourceScope[]
    onScope: (scope: string) => void
}): JSX.Element {
    const { hogs } = useValues(hogsLogic({ project }))
    const { run, busy, error } = useHogCommand(project, hog)
    const [expanded, setExpanded] = useState(false)
    const [pending, setPending] = useState<string | null>(null)
    const [added, setAdded] = useState<Set<string>>(new Set())
    const [asked, setAsked] = useState('')
    const [allowing, setAllowing] = useState(false)
    const [approvalError, setApprovalError] = useState('')
    const base = replicaUrl(project) + '/sources'
    const all = scope === 'all'
    const current = [...fixedScopes, ...scopes, hogsScope].find((f) => f.key === scope)

    const posthog = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<Source[]> =>
                (all && query) || scope === 'posthog'
                    ? api.get<Source[]>(
                          base + '/posthog/?q=' + encodeURIComponent(query) + (query ? '' : '&kinds=' + POSTHOG_KINDS),
                          { signal }
                      )
                    : [],
            [all, scope, query, base]
        )
    )
    const wantsGithub = scope === 'github' || (all && !!query)
    const github = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<Source[]> => (wantsGithub ? repositories(signal) : []),
            [wantsGithub]
        )
    )
    const remote = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<Found> => {
                if (scope.startsWith('providers/')) {
                    return { items: await api.get<Source[]>(base + '/' + scope + '/', { signal }) }
                }
                if (!scope.startsWith('servers/') || !query) {
                    return { items: [] }
                }
                const response = await api.get<{ items: Source[]; status: string; detail: string; tool?: string }>(
                    base + '/' + scope + '/?q=' + encodeURIComponent(query),
                    { signal }
                )
                return {
                    items: response.items,
                    approvalTool: response.status === 'needs_approval' ? response.tool : undefined,
                    detail: response.status === 'ok' ? undefined : response.detail || undefined,
                }
            },
            [scope, query, base]
        )
    )
    const otherHogs = Object.values(hogs ?? {})
        .map((snapshot) => snapshot.state.topic)
        .filter((topic) => topic.id !== hog)
        .map((topic) => ({ connection: 'topic', kind: 'topic', key: topic.id, label: topic.name }))
    const unlinked = (items: Source[] | undefined): Source[] | undefined =>
        items?.filter((source) => !sourceMatches(watches, source).linked || added.has(sourceId(source)))

    const sections: {
        key: string
        title: string
        items: Source[] | undefined
        loading: boolean
        failed?: string
        retry?: () => void
    }[] = all
        ? [
              {
                  key: 'posthog',
                  title: 'PostHog',
                  items: unlinked(posthog.value),
                  loading: loading(posthog),
                  failed: posthog.error,
                  retry: posthog.retry,
              },
              {
                  key: 'github',
                  title: 'GitHub',
                  items: unlinked(github.value?.filter((s) => matches(s, query))),
                  loading: loading(github),
                  failed: github.error,
                  retry: github.retry,
              },
              {
                  key: 'topic',
                  title: 'Hogs',
                  items: unlinked(otherHogs.filter((s) => matches(s, query))),
                  loading: false,
              },
          ]
        : [
              {
                  key: scope,
                  title: current?.title ?? '',
                  items: unlinked(
                      scope === 'posthog'
                          ? posthog.value
                          : scope === 'github'
                            ? github.value?.filter((s) => matches(s, query))
                            : scope === 'topic'
                              ? otherHogs.filter((s) => matches(s, query))
                              : scope.startsWith('servers/')
                                ? remote.value?.items
                                : remote.value?.items.filter((s) => matches(s, query))
                  ),
                  loading:
                      scope === 'posthog' ? loading(posthog) : scope === 'github' ? loading(github) : loading(remote),
                  failed: scope === 'posthog' ? posthog.error : scope === 'github' ? github.error : remote.error,
                  retry: scope === 'posthog' ? posthog.retry : scope === 'github' ? github.retry : remote.retry,
              },
          ]
    const shown = sections.filter((section) => section.loading || section.failed || section.items?.length)

    const add = async (source: Source): Promise<void> => {
        const { reference } = sourceMatches(watches, source)
        setPending(sourceId(source))
        const ok = await run({
            kind: 'AddContextSource',
            by_agent: false,
            source: {
                connection: source.connection,
                kind: source.kind,
                key: source.key,
                label: source.label,
                id: crypto.randomUUID(),
            },
        })
        if (ok && reference) {
            await run({ kind: 'RemoveContextSource', source: reference.id })
        }
        if (ok) {
            setAdded((prev) => new Set(prev).add(sourceId(source)))
        }
        setPending(null)
    }
    const askAgent = async (): Promise<void> => {
        if (
            await run({
                kind: 'Chat',
                text: 'Link this source to the Hog: ' + query,
                message_id: crypto.randomUUID(),
                task_id: crypto.randomUUID(),
            })
        ) {
            setAsked(query)
        }
    }

    return (
        <div className="HogsSourceResults">
            {remote.value?.approvalTool && current?.installation && (
                <Item tone="warning" size="sm">
                    <ItemContent>
                        <ItemTitle>Allow this Hog to search {current.title}</ItemTitle>
                        <ItemDescription>
                            This lets the {remote.value.approvalTool} tool run as you type. You can change it in MCP
                            server settings.
                        </ItemDescription>
                        {approvalError && <ItemDescription role="alert">{approvalError}</ItemDescription>}
                    </ItemContent>
                    <ItemActions>
                        <Button
                            size="sm"
                            variant="outline"
                            loading={allowing}
                            data-attr="hogs-source-allow-search"
                            onClick={async () => {
                                const tool = remote.value?.approvalTool
                                if (!tool || !current.installation) {
                                    return
                                }
                                setAllowing(true)
                                setApprovalError('')
                                try {
                                    await mcpServerInstallationsToolsPartialUpdate(
                                        String(project),
                                        current.installation,
                                        encodeURIComponent(tool),
                                        { approval_state: 'approved' }
                                    )
                                    remote.retry()
                                } catch (cause) {
                                    setApprovalError(failureMessage(cause, 'Could not allow search. Try again.'))
                                } finally {
                                    setAllowing(false)
                                }
                            }}
                        >
                            Allow search
                        </Button>
                    </ItemActions>
                </Item>
            )}
            {remote.value?.detail && !remote.value.approvalTool && (
                <p className="HogsSourceResults__note">{remote.value.detail}</p>
            )}
            {shown.map((section) => {
                const limit = all ? ALL_LIMIT : expanded ? Infinity : LIST_LIMIT
                const items = section.items ?? []
                return (
                    <section key={section.key}>
                        <h3 className="HogsKnowledgeLabel">Add from {section.title}</h3>
                        {section.failed ? (
                            <p className="HogsSourceResults__note" role="alert">
                                Could not search {section.title}.{' '}
                                {section.retry && (
                                    <Button size="xs" variant="link-muted" onClick={section.retry}>
                                        Retry
                                    </Button>
                                )}
                            </p>
                        ) : section.loading && !items.length ? (
                            <p className="HogsSourceResults__note" role="status">
                                <Spinner /> Searching {section.title}…
                            </p>
                        ) : (
                            <div className="HogsKnowledgeList">
                                {items.slice(0, limit).map((source) => {
                                    const id = sourceId(source)
                                    const done = added.has(id)
                                    return (
                                        <div key={id} className="HogsListRow" data-compact="">
                                            <div className="HogsListRow__head">
                                                <div className="HogsListRow__main">
                                                    <HogSourceIcon connection={source.connection} />
                                                    <span className="HogsKnowledgeRow__body">
                                                        <span className="HogsKnowledgeRow__text">{source.label}</span>
                                                        <span className="HogsKnowledgeRow__meta">
                                                            {[sourceKindLabel(source), source.detail]
                                                                .filter(Boolean)
                                                                .join(' · ')}
                                                        </span>
                                                    </span>
                                                </div>
                                                <Button
                                                    size="sm"
                                                    variant="outline"
                                                    data-attr="hogs-source-add"
                                                    disabled={done || (busy && pending !== id)}
                                                    loading={pending === id}
                                                    onClick={() => void add(source)}
                                                >
                                                    {done ? (
                                                        <>
                                                            <IconCheck /> Added
                                                        </>
                                                    ) : (
                                                        'Add'
                                                    )}
                                                </Button>
                                            </div>
                                        </div>
                                    )
                                })}
                            </div>
                        )}
                        {all && items.length > ALL_LIMIT && (
                            <Button
                                size="sm"
                                variant="link-muted"
                                className="HogsInlineAction"
                                onClick={() => onScope(section.key)}
                            >
                                Show all {items.length} from {section.title}
                            </Button>
                        )}
                        {!all && !expanded && items.length > LIST_LIMIT && (
                            <Button
                                size="sm"
                                variant="link-muted"
                                className="HogsInlineAction"
                                onClick={() => setExpanded(true)}
                            >
                                Show {items.length - LIST_LIMIT} more
                            </Button>
                        )}
                    </section>
                )
            })}
            {!shown.length && scope.startsWith('servers/') && !query && (
                <p className="HogsSourceResults__note">Type to search {current?.title}.</p>
            )}
            {!shown.length && query && <p className="HogsSourceResults__note">Nothing new to add for “{query}”.</p>}
            {query &&
                (asked === query ? (
                    <p className="HogsSourceResults__note" role="status">
                        Sent to chat. <Link to={hogUrl(hog)}>Open chat</Link>
                    </p>
                ) : (
                    <Button
                        size="sm"
                        variant="link-muted"
                        className="HogsInlineAction"
                        data-attr="hogs-source-ask-agent"
                        disabled={busy}
                        onClick={() => void askAgent()}
                    >
                        Can’t find it? Ask the agent to find “{query}”
                    </Button>
                ))}
            {error && (
                <p className="HogsSourceResults__note text-danger" role="alert">
                    {error}
                </p>
            )}
        </div>
    )
}
