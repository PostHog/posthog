import { ExternalLink, Play, RefreshCw } from 'lucide-react'
import { useEffect, useId, useMemo, useState } from 'react'

import {
    Button,
    Combobox,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxInput,
    ComboboxItem,
    ComboboxList,
    Field,
    FieldLabel,
    Spinner,
    Text,
} from '@posthog/quill'

import { type HomeTrack, trackAction } from '../track'
import {
    type ChatProjectCheck,
    loadRepositories,
    mergeRepositoryPages,
    preselectedRepository,
    type RepositoryLoad,
    searchRepositories,
    type SetupAgentStart,
    setupAgentStarter,
    type StartedRun,
} from './github-path'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import type { PostHogToolCaller } from './posthog-tools'

const SEARCH_DELAY_MS = 300
const MIN_SEARCH_LENGTH = 2

type StartState = { state: 'idle' } | { state: 'starting' } | Exclude<SetupAgentStart, { state: 'started' }>

type SearchState = 'idle' | 'searching' | 'failed'

const ASK_IN_CHAT = 'Ask in the chat to start the setup agent on your repository.'
const UNWRITABLE =
    "PostHog's GitHub app can't open pull requests in this repository. Give the app write access to it in GitHub."

const LOAD_FAILURES: Record<Exclude<RepositoryLoad, { state: 'ready' }>['reason'], string> = {
    no_connection:
        "Couldn't find a GitHub connection in this project. Connect GitHub in PostHog's integration settings, then try again.",
    no_repositories:
        "PostHog's GitHub app can't see any repositories. Give it access to your repository in GitHub, then try again.",
    error: "Couldn't load your repositories.",
    unsupported: ASK_IN_CHAT,
}

export function RepositoryPicker({
    caller,
    checkProject,
    projectName,
    integrationsUrl,
    openLink,
    track,
    initialRepository,
    onStarted,
}: {
    caller: PostHogToolCaller | null
    checkProject: () => Promise<ChatProjectCheck>
    projectName: string
    integrationsUrl: string
    openLink: OpenLink
    track: HomeTrack
    initialRepository: string | null
    onStarted: (run: StartedRun) => void
}): JSX.Element {
    const inputId = useId()
    const [load, setLoad] = useState<RepositoryLoad | null>(null)
    const [attempt, setAttempt] = useState(0)
    const [selected, setSelected] = useState<string | null>(initialRepository)
    const [query, setQuery] = useState('')
    const [search, setSearch] = useState<SearchState>('idle')
    const [searchAttempt, setSearchAttempt] = useState(0)
    const [start, setStart] = useState<StartState>({ state: 'idle' })
    const startAgent = useMemo(() => (caller ? setupAgentStarter(caller, checkProject) : null), [caller, checkProject])

    useEffect(() => {
        if (!caller) {
            return
        }
        let cancelled = false
        setLoad(null)
        void loadRepositories(caller).then((loaded) => {
            if (cancelled) {
                return
            }
            setLoad(loaded)
            const preselected = loaded.state === 'ready' ? preselectedRepository(loaded.page) : null
            if (preselected) {
                setSelected((current) => current ?? preselected)
            }
        })
        return () => {
            cancelled = true
        }
    }, [caller, attempt])

    const ready = load?.state === 'ready' ? load : null
    const integrationIds = ready?.integrationIds
    const listIsPartial = ready?.page.hasMore === true

    useEffect(() => {
        const term = query.trim()
        if (!caller || !integrationIds || !listIsPartial || term.length < MIN_SEARCH_LENGTH) {
            return
        }
        let cancelled = false
        const timer = setTimeout(() => {
            setSearch('searching')
            void searchRepositories(caller, integrationIds, term).then((found) => {
                if (cancelled) {
                    return
                }
                setSearch(found ? 'idle' : 'failed')
                if (found) {
                    setLoad((current) =>
                        current?.state === 'ready'
                            ? { ...current, page: mergeRepositoryPages([current.page, found]) }
                            : current
                    )
                }
            })
        }, SEARCH_DELAY_MS)
        return () => {
            cancelled = true
            clearTimeout(timer)
            setSearch('idle')
        }
    }, [caller, integrationIds, listIsPartial, query, searchAttempt])

    const repositories = useMemo(() => ready?.page.repositories ?? [], [ready])
    const names = useMemo(() => repositories.map((repository) => repository.fullName), [repositories])
    const unwritable = useMemo(
        () => new Set(repositories.flatMap((repository) => (repository.canPush ? [] : [repository.fullName]))),
        [repositories]
    )

    const startRun = async (): Promise<void> => {
        if (!startAgent || !selected) {
            return
        }
        setStart({ state: 'starting' })
        const outcome = await startAgent(selected)
        trackAction(track, 'start_setup_agent', { started: outcome.state === 'started', outcome: outcome.state })
        if (outcome.state === 'started') {
            onStarted({ runId: outcome.runId, url: outcome.url, repository: selected })
            return
        }
        setStart(outcome)
    }

    if (!caller) {
        return (
            <Text size="sm" variant="muted">
                {ASK_IN_CHAT}
            </Text>
        )
    }
    if (load === null) {
        return (
            <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                <Spinner />
                <span>Loading your repositories</span>
            </div>
        )
    }
    if (load.state === 'failed') {
        return (
            <div className="flex flex-wrap items-center gap-3">
                <Text size="sm" variant="muted" role="status">
                    {LOAD_FAILURES[load.reason]}
                </Text>
                {load.reason === 'no_connection' ? (
                    <LinkButton url={integrationsUrl} openLink={openLink}>
                        Open integration settings
                        <ExternalLink />
                    </LinkButton>
                ) : null}
                {load.reason === 'unsupported' ? null : (
                    <Button variant="outline" onClick={() => setAttempt((count) => count + 1)}>
                        <RefreshCw />
                        Try again
                    </Button>
                )}
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-3">
            <Field>
                <FieldLabel htmlFor={inputId}>Repository</FieldLabel>
                <Combobox
                    items={names}
                    value={selected}
                    onValueChange={(value: string | null) => {
                        setSelected(value)
                        setStart({ state: 'idle' })
                    }}
                    onInputValueChange={(value, details) => {
                        if (details.reason === 'input-change') {
                            setQuery(value)
                        }
                    }}
                >
                    <ComboboxInput id={inputId} placeholder="Search your repositories" className="max-w-md" />
                    <ComboboxContent>
                        <ComboboxEmpty>
                            {search === 'searching'
                                ? 'Searching your repositories'
                                : search === 'failed'
                                  ? "Couldn't search your repositories."
                                  : 'No matching repositories'}
                        </ComboboxEmpty>
                        <ComboboxList>
                            {(name: string) => (
                                <ComboboxItem
                                    key={name}
                                    value={name}
                                    disabledReason={unwritable.has(name) ? UNWRITABLE : undefined}
                                >
                                    {name}
                                </ComboboxItem>
                            )}
                        </ComboboxList>
                    </ComboboxContent>
                </Combobox>
            </Field>
            {search === 'failed' ? (
                <div className="flex flex-wrap items-center gap-3">
                    <Text size="sm" variant="destructive" role="alert">
                        Couldn't search your repositories.
                    </Text>
                    <Button variant="outline" onClick={() => setSearchAttempt((count) => count + 1)}>
                        <RefreshCw />
                        Search again
                    </Button>
                </div>
            ) : null}
            <Button
                variant="primary"
                className="self-start"
                loading={start.state === 'starting'}
                disabledReason={
                    !selected ? 'Choose a repository first.' : unwritable.has(selected) ? UNWRITABLE : undefined
                }
                onClick={() => void startRun()}
            >
                <Play />
                Start the setup agent
            </Button>
            <StartOutcome start={start} projectName={projectName} />
        </div>
    )
}

function StartOutcome({ start, projectName }: { start: StartState; projectName: string }): JSX.Element | null {
    switch (start.state) {
        case 'failed':
            return (
                <Text size="sm" variant="destructive" role="alert">
                    {start.detail ?? "Couldn't start the setup agent. Try again, or use another option on this page."}
                </Text>
            )
        case 'other_project':
            return (
                <Text size="sm" variant="destructive" role="alert">
                    This chat is using another PostHog project,{' '}
                    {start.chatProject.name || `project ${start.chatProject.id}`}, so the setup agent didn't start. Ask
                    in the chat to switch to {projectName}, then try again.
                </Text>
            )
        case 'project_unconfirmed':
            return (
                <Text size="sm" variant="destructive" role="alert">
                    Couldn't confirm that this chat is using {projectName}, so the setup agent didn't start. Try again.
                </Text>
            )
        case 'unsupported':
            return (
                <Text size="sm" variant="muted" role="status">
                    {ASK_IN_CHAT}
                </Text>
            )
        default:
            return null
    }
}
