import './hogWork.scss'
import './hogReports.scss'

import { useActions } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import {
    IconBolt,
    IconClock,
    IconGitBranch,
    IconLetter,
    IconCode,
    IconSearch,
    IconChevronRight,
    IconPlay,
    IconPlus,
} from '@posthog/icons'
import { Button, Switch } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'
import { signalsScoutConfigUpdate } from 'products/signals/frontend/generated/api'
import {
    hogFlowsInvocationResultsRetrieve,
    hogFlowsPartialUpdate,
    hogFlowsRunCreate,
} from 'products/workflows/frontend/generated/api'
import type { HogInvocationResultApi } from 'products/workflows/frontend/generated/api.schemas'

import { HogComposerFrame } from './HogChatComposer'
import { HogFloat } from './HogFloat'
import { HogLoading } from './HogLoading'
import { hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { Routine, Scout, WorkProps, useWorkRead, useWorkState, variantName } from './hogWorkState'
import { replicaUrl } from './replica'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

interface WorkflowDetails {
    manual_run_allowed: boolean
    enabled: boolean
    trigger: string
    graph: { id: string; name: string; detail?: string; kind: string; depth?: number; branch?: string }[]
}

const stepIcons: Record<string, typeof IconCode> = {
    trigger: IconBolt,
    delay: IconClock,
    wait_until_condition: IconClock,
    wait_until_time_window: IconClock,
    conditional_branch: IconGitBranch,
    random_cohort_branch: IconGitBranch,
    function_email: IconLetter,
    function_sms: IconLetter,
    function_push: IconLetter,
}

function RoutinePage(props: WorkProps & { routine: Routine }): JSX.Element {
    const { routine, project, hog } = props
    const details = useWorkRead<WorkflowDetails>(
        `${replicaUrl(project)}/routines/${encodeURIComponent(hog)}/${encodeURIComponent(routine.id)}/`
    )
    const [history, setHistory] = useState<HogInvocationResultApi[]>([])
    const [historyError, setHistoryError] = useState('')
    const [failure, setFailure] = useState('')
    const [receipt, setReceipt] = useState('')
    const [busy, setBusy] = useState(false)
    const [refresh, setRefresh] = useState(0)
    const requestKey = useRef<string>()
    useEffect(() => {
        let active = true
        const update = (): void => {
            void hogFlowsInvocationResultsRetrieve(String(project), routine.external_id, { limit: 10 })
                .then((rows) => {
                    if (active) {
                        setHistory(rows)
                        setHistoryError('')
                    }
                })
                .catch((err) => {
                    if (active) {
                        setHistoryError(err instanceof Error ? err.message : 'Could not load recent runs.')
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
    const action = async (start: boolean): Promise<void> => {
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
            setFailure(e instanceof Error ? e.message : 'Could not update this routine.')
        } finally {
            setBusy(false)
        }
    }
    return (
        <article className="HogsWorkDetail space-y-3">
            <header className="HogsRoutineHead">
                <span className="HogsRoutineTile">
                    <IconGitBranch />
                </span>
                <div>
                    <h3>{routine.name}</h3>
                    <small>
                        {[
                            details.data?.trigger || routine.trigger,
                            details.data && (details.data.enabled ? 'On' : 'Off'),
                        ]
                            .filter(Boolean)
                            .join(' · ')}
                    </small>
                </div>
            </header>
            <div className="HogsRoutineControls">
                <Button
                    variant="outline"
                    size="sm"
                    render={<LinkPrimitive to={urls.workflow(routine.external_id, 'workflow')} />}
                >
                    Open workflow
                </Button>
                {details.data && (
                    <>
                        <Switch
                            size="sm"
                            checked={details.data.enabled}
                            disabled={busy}
                            onCheckedChange={() => void action(false)}
                        >
                            Enabled
                        </Switch>
                        <Button
                            disabled={
                                busy ||
                                !details.data.enabled ||
                                !details.data.manual_run_allowed ||
                                !!routine.uncertain_manual_run ||
                                variantName(routine.health) === 'Failing'
                            }
                            onClick={() => void action(true)}
                        >
                            <IconPlay /> Run now
                        </Button>
                    </>
                )}
            </div>
            {details.data?.graph.length ? (
                <section>
                    <h4>Workflow</h4>
                    <ol className="HogsWorkFlow">
                        {details.data.graph
                            .filter((step) => step.kind !== 'exit')
                            .map((step) => {
                                const Icon = stepIcons[step.kind] ?? IconCode
                                return (
                                    <li
                                        key={step.id}
                                        className={
                                            ['ms-0', 'ms-4', 'ms-8', 'ms-12', 'ms-16', 'ms-20'][
                                                Math.max(0, Math.min(step.depth ?? 0, 5))
                                            ]
                                        }
                                    >
                                        <span className="HogsRoutineTile">
                                            <Icon />
                                        </span>
                                        <div>
                                            {step.branch && <small>{step.branch}</small>}
                                            <strong>{step.name}</strong>
                                            {step.detail && <p>{step.detail}</p>}
                                        </div>
                                    </li>
                                )
                            })}
                    </ol>
                </section>
            ) : null}
            <h4>Recent runs</h4>
            {receipt && !history.some((h) => h.invocation_id === receipt) && <p role="status">Run requested</p>}
            {history.length
                ? history.map((r) => (
                      <details key={r.invocation_id} className="border-b py-2">
                          <summary>
                              {r.status} · {new Date(r.started_at ?? r.scheduled_at).toLocaleString()}
                          </summary>
                          <p>
                              {r.duration_ms != null ? `${r.duration_ms} ms · ` : ''}
                              {r.attempts} attempts
                          </p>
                          {r.error_message && <p>{r.error_message}</p>}
                          <Link to={urls.workflow(routine.external_id, 'invocations')}>View in Workflows</Link>
                      </details>
                  ))
                : !historyError && <p className="HogsMuted">No recent runs.</p>}
            {(failure || details.error || historyError) && (
                <p role="alert">
                    {failure || details.error || historyError}{' '}
                    <Button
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
function ScoutPage(props: WorkProps & { scout: Scout }): JSX.Element {
    const { scout } = props
    const state = useWorkState(props.project, props.hog)
    const { refresh } = useActions(hogsLogic({ project: props.project }))
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState('')
    return (
        <article className="HogsWorkDetail space-y-3">
            <header className="HogsRoutineHead">
                <span className="HogsRoutineTile">
                    <IconSearch />
                </span>
                <div>
                    <h3>{scout.name}</h3>
                    <small>Scout · {scout.enabled ? 'On' : 'Off'}</small>
                </div>
            </header>
            <div className="HogsReportDetail__controls">
                <Button
                    variant="outline"
                    size="sm"
                    render={
                        <LinkPrimitive
                            to={`/project/${props.project}/inbox/scouts/${encodeURIComponent(scout.skill_name)}`}
                        />
                    }
                >
                    Open scout in PostHog
                </Button>
                <Switch
                    size="sm"
                    checked={scout.enabled}
                    aria-label="Scout enabled"
                    disabled={busy}
                    onCheckedChange={async (enabled) => {
                        setBusy(true)
                        setError('')
                        try {
                            await signalsScoutConfigUpdate(String(props.project), scout.id, { enabled })
                            refresh()
                        } catch (e) {
                            setError(e instanceof Error ? e.message : 'Could not update the scout.')
                        } finally {
                            setBusy(false)
                        }
                    }}
                >
                    Enabled
                </Switch>
            </div>
            <h4>Recent findings</h4>
            <div className="HogsScoutFindings">
                {(scout.reports ?? []).map((r) => {
                    const localThread = state?.threads.find((t) => t.report_sources?.external?.id === r.id)
                    return (
                        <article className="HogsScoutFinding" key={r.id}>
                            <span className="HogsRoutineTile">
                                <IconLetter />
                            </span>
                            <div>
                                <LinkPrimitive
                                    className="HogsScoutFinding__title"
                                    to={
                                        localThread
                                            ? hogUrl(props.hog, 'inbox', localThread.id)
                                            : `/project/${props.project}/inbox/reports/${r.id}`
                                    }
                                >
                                    {r.title}
                                </LinkPrimitive>
                                <div className="HogsScoutFinding__preview">
                                    <QuillAssistantMarkdown id={r.id} content={r.summary.split(/\n\s*\n/)[0]} />
                                </div>
                            </div>
                            <IconChevronRight />
                        </article>
                    )
                })}
            </div>
            {!scout.reports?.length && <p className="HogsMuted">No findings yet.</p>}
            {error && <p role="alert">{error}</p>}
        </article>
    )
}
function NewRoutine(props: WorkProps): JSX.Element {
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const [prompt, setPrompt] = useState('')
    const field = useRef<HTMLTextAreaElement>(null)
    useEffect(() => {
        field.current?.focus()
    }, [])
    useEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !event.defaultPrevented && !busy) {
            event.preventDefault()
            props.onItem(null)
        }
    })
    const create = async (): Promise<void> => {
        if (
            prompt.trim() &&
            (await run({
                kind: 'Chat',
                message_id: crypto.randomUUID(),
                task_id: crypto.randomUUID(),
                text: 'Create a PostHog workflow for this Hog: ' + prompt.trim(),
            }))
        ) {
            router.actions.push(hogUrl(props.hog))
        }
    }
    return (
        <section className="HogsCreateForm">
            <header>
                <h3>New routine</h3>
                <p>The Hog sets up a PostHog workflow and reports back in chat.</p>
            </header>
            <HogComposerFrame
                value={prompt}
                onChange={setPrompt}
                onSubmit={() => void create()}
                placeholder="Describe the routine and when it should run"
                busy={busy}
                submitLabel="Create routine"
                textAreaRef={field}
            />
            <footer>
                {error && <p role="alert">{error}</p>}
                <Button size="sm" disabled={busy} onClick={() => props.onItem(null)}>
                    <kbd>Esc</kbd> Cancel
                </Button>
            </footer>
        </section>
    )
}

export function HogRoutines(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    const header = useHogHeaderActions()
    if (!state) {
        return <HogLoading label="Loading routines…" />
    }
    const routines = (state.topic.routines ?? []).filter((r) => r.backend === 'posthog')
    const routine = routines.find((r) => r.id === props.item)
    const scout = state.scouts?.find((s) => s.id === props.item)
    if (routine) {
        return <RoutinePage {...props} key={routine.id} routine={routine} />
    }
    if (scout) {
        return <ScoutPage {...props} key={scout.id} scout={scout} />
    }
    if (props.item === 'new') {
        return <NewRoutine {...props} />
    }
    if (!routines.length && !state.scouts?.length) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>No routines yet</h3>
                <p>Routines and Scouts run on a schedule and report back to this Hog.</p>
                <Button variant="outline" onClick={() => props.onItem('new')}>
                    <IconPlus />
                    New routine
                </Button>
            </section>
        )
    }
    return (
        <section className="HogsRoutines space-y-3">
            {header &&
                createPortal(
                    <Button size="sm" variant="outline" onClick={() => props.onItem('new')}>
                        <IconPlus />
                        New routine
                    </Button>,
                    header
                )}
            {!!state.scouts?.length && (
                <div>
                    <h4>Scouts</h4>
                    {state.scouts.map((s) => (
                        <button type="button" className="HogsRoutineCard" key={s.id} onClick={() => props.onItem(s.id)}>
                            <span className="HogsRoutineTile">
                                <IconSearch />
                            </span>
                            <strong>{s.name}</strong>
                            <small className="HogsRoutineStatus" data-on={s.enabled}>
                                {s.enabled ? 'On' : 'Off'}
                            </small>
                            <IconChevronRight />
                        </button>
                    ))}
                </div>
            )}
            {!!routines.length && (
                <div>
                    <h4>Routines</h4>
                    {routines.map((r) => (
                        <button type="button" className="HogsRoutineCard" key={r.id} onClick={() => props.onItem(r.id)}>
                            <span className="HogsRoutineTile">
                                <IconGitBranch />
                            </span>
                            <span className="flex-1 text-left">
                                <strong>{r.name}</strong>
                                <small className="block text-left">{r.trigger}</small>
                            </span>
                            <small
                                className="HogsRoutineStatus"
                                data-on={r.enabled && variantName(r.health) !== 'Failing'}
                            >
                                {r.enabled === false
                                    ? 'Off'
                                    : variantName(r.health) === 'Failing'
                                      ? 'Needs attention'
                                      : variantName(r.health) === 'Ok'
                                        ? 'Healthy'
                                        : 'On'}
                            </small>
                            <IconChevronRight />
                        </button>
                    ))}
                </div>
            )}
        </section>
    )
}
