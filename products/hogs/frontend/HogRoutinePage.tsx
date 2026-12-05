import './hogKnowledge.scss'
import './hogWork.scss'

import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconPlay } from '@posthog/icons'
import { Button, Skeleton, Spinner, Switch } from '@posthog/quill'

import api from 'lib/api'
import { dayjs } from 'lib/dayjs'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { mcpServerInstallationsList } from 'products/mcp_store/frontend/generated/api'
import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'
import {
    hogFlowsInvocationResultsRetrieve,
    hogFlowsPartialUpdate,
    hogFlowsRetrieve,
    hogFlowsRunCreate,
} from 'products/workflows/frontend/generated/api'
import type { HogInvocationResultApi } from 'products/workflows/frontend/generated/api.schemas'

import { readRunOutput, routineSteps, runResultPrefix } from './hogRoutineSteps'
import { hogUrl } from './hogSections'
import { Routine, WorkProps, useWorkRead, variantName } from './hogWorkState'
import { failureMessage, replicaUrl } from './replica'
import { useHogHeaderActions } from './useHogHeaderActions'
import { useHogsResource } from './useHogsResource'

interface WorkflowDetails {
    manual_run_allowed: boolean
    enabled: boolean
    trigger: string
}

const statusLabels: Record<string, string> = {
    succeeded: 'Succeeded',
    success: 'Succeeded',
    failed: 'Failed',
    error: 'Failed',
    running: 'Running',
    queued: 'Queued',
    scheduled: 'Queued',
}

function statusTone(status: string): 'on' | 'off' | 'wait' {
    return ['failed', 'error'].includes(status) ? 'off' : ['succeeded', 'success'].includes(status) ? 'on' : 'wait'
}

function runBlockedReason(details: WorkflowDetails, routine: Routine): string | null {
    if (!details.enabled) {
        return 'Turn this routine on to run it.'
    }
    if (!details.manual_run_allowed) {
        return 'Only scheduled or manual routines can run on request. Change its trigger in Workflows.'
    }
    if (routine.uncertain_manual_run) {
        return 'The last run request did not confirm that it started. Check its status in Workflows.'
    }
    if (variantName(routine.health) === 'Failing') {
        return 'This routine is failing. Fix it in Workflows, then run it again.'
    }
    return null
}

function duration(ms: number | null): string {
    if (ms == null) {
        return ''
    }
    const seconds = Math.round(ms / 1000)
    return seconds < 60 ? `${Math.max(seconds, 1)}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`
}

function RunOutput({ project, hog, path }: { project: number; hog: string; path: string }): JSX.Element {
    const output = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<string> => {
                const response = await api.getResponse(
                    `${replicaUrl(project)}/topics/${hog}/files/${path.split('/').map(encodeURIComponent).join('/')}/`,
                    { signal }
                )
                return await response.text()
            },
            [project, hog, path]
        )
    )
    if (output.error) {
        return (
            <p className="HogsSectionIntro" role="alert">
                Could not load the output of this run.{' '}
                <Button size="xs" variant="link-muted" onClick={output.retry}>
                    Retry
                </Button>
            </p>
        )
    }
    if (output.value === undefined) {
        return (
            <div className="HogsRoutineSkeleton" role="status" aria-label="Loading output">
                <Skeleton className="h-3 w-4/5" />
                <Skeleton className="h-3 w-3/5" />
                <Skeleton className="h-3 w-2/3" />
            </div>
        )
    }
    const view = readRunOutput(output.value, path.endsWith('.md'))
    if (view.kind === 'links') {
        return (
            <ol className="HogsRoutine__results">
                {view.items.map((item, index) => (
                    <li key={index}>
                        {item.url ? (
                            <Link to={item.url} target="_blank">
                                {item.title}
                            </Link>
                        ) : (
                            item.title
                        )}
                    </li>
                ))}
            </ol>
        )
    }
    return path.endsWith('.md') ? (
        <QuillAssistantMarkdown id={path} content={view.text.slice(0, 20000)} />
    ) : (
        <pre className="HogsRoutine__json">{view.text.slice(0, 20000)}</pre>
    )
}

export function HogRoutinePage(props: WorkProps & { routine: Routine }): JSX.Element {
    const { routine, project, hog } = props
    const header = useHogHeaderActions()
    const details = useWorkRead<WorkflowDetails>(
        `${replicaUrl(project)}/routines/${encodeURIComponent(hog)}/${encodeURIComponent(routine.id)}/`
    )
    const flow = useHogsResource(
        useCallback(
            (signal: AbortSignal) => hogFlowsRetrieve(String(project), routine.external_id, { signal }),
            [project, routine.external_id]
        )
    )
    const connectors = useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<Map<string, string>> => {
                const page = await mcpServerInstallationsList(String(project), undefined, { signal })
                return new Map(
                    page.results.flatMap((row) => {
                        const label = row.display_name || row.name
                        return [
                            [row.id, label] as const,
                            ...(row.gateway_server_id ? [[row.gateway_server_id, label] as const] : []),
                        ]
                    })
                )
            },
            [project]
        )
    )
    const files = useHogsResource(
        useCallback(
            (signal: AbortSignal) => api.get<string[]>(`${replicaUrl(project)}/topics/${hog}/files/`, { signal }),
            [project, hog]
        )
    )
    const [history, setHistory] = useState<HogInvocationResultApi[]>([])
    const [historyError, setHistoryError] = useState('')
    const [failure, setFailure] = useState('')
    const [receipt, setReceipt] = useState('')
    const [busy, setBusy] = useState(false)
    const [refresh, setRefresh] = useState(0)
    const [open, setOpen] = useState<string | null>(null)
    const [fullPrompt, setFullPrompt] = useState(false)
    const [clipped, setClipped] = useState(false)
    const measure = useCallback((node: HTMLElement | null) => {
        if (node) {
            setClipped(node.scrollHeight > node.clientHeight + 1)
        }
    }, [])
    const requestKey = useRef<string>()

    useEffect(() => {
        let active = true
        const update = (): void => {
            void hogFlowsInvocationResultsRetrieve(String(project), routine.external_id, { limit: 10, after: '-30d' })
                .then((rows) => {
                    if (active) {
                        setHistory(rows)
                        setHistoryError('')
                    }
                })
                .catch((err) => {
                    if (active) {
                        setHistoryError(failureMessage(err, 'Could not load recent runs. Try again.'))
                    }
                })
        }
        update()
        const timer = window.setInterval(update, 10000)
        return () => {
            active = false
            window.clearInterval(timer)
        }
    }, [project, routine.external_id, refresh])

    const act = async (start: boolean): Promise<void> => {
        if (!details.data || busy) {
            return
        }
        setBusy(true)
        setFailure('')
        try {
            if (start) {
                requestKey.current ??= crypto.randomUUID()
                const result = await hogFlowsRunCreate(
                    String(project),
                    routine.external_id,
                    { variables: {} },
                    { headers: { 'Idempotency-Key': requestKey.current } }
                )
                setReceipt(result.invocation_id)
                requestKey.current = undefined
            } else {
                await hogFlowsPartialUpdate(String(project), routine.external_id, {
                    status: details.data.enabled ? 'archived' : 'active',
                })
                details.reload()
            }
            setRefresh((i) => i + 1)
        } catch (e) {
            setFailure(failureMessage(e, 'Could not update this routine. Try again.'))
        } finally {
            setBusy(false)
        }
    }

    const steps = routineSteps(
        flow.value?.actions,
        details.data?.trigger || routine.trigger,
        connectors.value ?? new Map()
    )
    const blocked = details.data ? runBlockedReason(details.data, routine) : null
    const outputFor = (runId: string): string | undefined => {
        const paths = (files.value ?? []).filter((path) => path.startsWith(runResultPrefix(routine.external_id, runId)))
        return paths.find((path) => path.endsWith('.md')) ?? paths[0]
    }

    return (
        <article className="HogsSection HogsKnowledge HogsRoutine" data-section="routine">
            {header &&
                details.data &&
                createPortal(
                    <Button
                        size="sm"
                        variant="outline"
                        data-attr="hogs-routine-run"
                        disabled={busy}
                        disabledReason={blocked ?? undefined}
                        onClick={() => void act(true)}
                    >
                        <IconPlay /> Run now
                    </Button>,
                    header
                )}
            <div className="HogsRoutine__status">
                {details.data ? (
                    <Switch
                        size="sm"
                        checked={details.data.enabled}
                        disabled={busy}
                        data-attr="hogs-routine-toggle"
                        onCheckedChange={() => void act(false)}
                    >
                        {details.data.enabled ? 'On' : 'Off'}
                    </Switch>
                ) : (
                    <Spinner />
                )}
                {blocked && <span className="HogsRoutine__blocked">{blocked}</span>}
                <Link subtle className="HogsRoutine__open" to={urls.workflow(routine.external_id, 'workflow')}>
                    Open in Workflows
                </Link>
            </div>

            <section>
                <h3 className="HogsKnowledgeLabel">What it does</h3>
                {flow.error ? (
                    <p className="HogsSectionIntro" role="alert">
                        Could not load the steps of this routine.{' '}
                        <Button size="xs" variant="link-muted" onClick={flow.retry}>
                            Retry
                        </Button>
                    </p>
                ) : !flow.value ? (
                    <div className="HogsRoutineSkeleton" role="status" aria-label="Loading steps">
                        <Skeleton className="h-4 w-1/2" />
                        <Skeleton className="h-4 w-2/5" />
                        <Skeleton className="h-4 w-3/5" />
                    </div>
                ) : (
                    <ol className="HogsRoutine__steps">
                        {steps.map((step) => (
                            <li key={step.id} data-kind={step.kind}>
                                <span className="HogsRoutine__title">{step.title}</span>
                                {step.prompt && (
                                    <blockquote
                                        className="HogsRoutine__prompt"
                                        data-full={fullPrompt ? '' : undefined}
                                        ref={fullPrompt ? undefined : measure}
                                    >
                                        {step.prompt}
                                    </blockquote>
                                )}
                                {step.prompt && (clipped || fullPrompt) && (
                                    <Button
                                        size="sm"
                                        variant="link-muted"
                                        className="HogsInlineAction"
                                        data-attr="hogs-routine-prompt-toggle"
                                        onClick={() => setFullPrompt((v) => !v)}
                                    >
                                        {fullPrompt ? 'Show less' : 'Show all'}
                                    </Button>
                                )}
                                {step.kind !== 'tool' && step.uses && step.uses.length > 0 && (
                                    <span className="HogsKnowledgeRow__meta">Can use {step.uses.join(' · ')}</span>
                                )}
                                {step.arguments && step.arguments.length > 0 && (
                                    <dl className="HogsRoutine__args">
                                        {step.arguments.map(([key, value]) => (
                                            <div key={key}>
                                                <dt>{key}</dt>
                                                <dd>{value}</dd>
                                            </div>
                                        ))}
                                    </dl>
                                )}
                                {(step.detail || (step.kind === 'tool' && step.uses?.length)) && (
                                    <span className="HogsKnowledgeRow__meta">
                                        {[
                                            step.detail,
                                            step.kind === 'tool' && step.uses?.length && `via ${step.uses.join(', ')}`,
                                        ]
                                            .filter(Boolean)
                                            .join(' · ')}
                                    </span>
                                )}
                            </li>
                        ))}
                    </ol>
                )}
            </section>

            <section>
                <h3 className="HogsKnowledgeLabel">Recent runs{history.length > 0 && ` · ${history.length}`}</h3>
                {receipt && !history.some((h) => h.invocation_id === receipt) && (
                    <p className="HogsSectionIntro" role="status">
                        <Spinner /> Run requested
                    </p>
                )}
                {history.length ? (
                    <div className="HogsKnowledgeList">
                        {history.map((run) => {
                            const expanded = open === run.invocation_id
                            const path = outputFor(run.invocation_id)
                            const tone = statusTone(run.status)
                            return (
                                <div key={run.invocation_id} className="HogsListRow">
                                    <div className="HogsListRow__head">
                                        <button
                                            type="button"
                                            className="HogsListRow__main HogsRoutine__run"
                                            aria-expanded={expanded}
                                            data-attr="hogs-routine-run-open"
                                            onClick={() => setOpen(expanded ? null : run.invocation_id)}
                                        >
                                            <span
                                                className="HogsGoalStatus"
                                                data-status={tone === 'wait' ? undefined : tone}
                                            >
                                                {statusLabels[run.status] ?? run.status}
                                            </span>
                                            <span className="HogsKnowledgeRow__meta">
                                                {[
                                                    dayjs(run.started_at ?? run.scheduled_at).format('MMM D, h:mm A'),
                                                    duration(run.duration_ms),
                                                ]
                                                    .filter(Boolean)
                                                    .join(' · ')}
                                            </span>
                                            <IconChevronRight className="HogsListRow__chevron" />
                                        </button>
                                    </div>
                                    {expanded && (
                                        <div className="HogsRoutine__output">
                                            {run.error_message && (
                                                <p className="HogsRoutine__error">{run.error_message}</p>
                                            )}
                                            {path ? (
                                                <RunOutput project={project} hog={hog} path={path} />
                                            ) : (
                                                !run.error_message && (
                                                    <p className="HogsSectionIntro">
                                                        No output was saved for this run.
                                                    </p>
                                                )
                                            )}
                                            <p className="HogsRoutine__links">
                                                {path && (
                                                    <Link subtle to={hogUrl(hog, 'files', path)}>
                                                        Open in Files
                                                    </Link>
                                                )}
                                                <Link subtle to={urls.workflow(routine.external_id, 'invocations')}>
                                                    Open in Workflows
                                                </Link>
                                            </p>
                                        </div>
                                    )}
                                </div>
                            )
                        })}
                    </div>
                ) : (
                    !historyError && <p className="HogsSectionIntro">No runs yet.</p>
                )}
            </section>
            {(failure || details.error || historyError) && (
                <p role="alert" className="text-danger">
                    {failure || details.error || historyError}{' '}
                    <Button
                        size="sm"
                        variant="link-muted"
                        onClick={() => {
                            details.reload()
                            setRefresh((i) => i + 1)
                        }}
                    >
                        Retry
                    </Button>
                </p>
            )}
        </article>
    )
}
