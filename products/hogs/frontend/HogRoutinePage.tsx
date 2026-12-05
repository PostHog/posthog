import './hogKnowledge.scss'
import './hogWork.scss'

import { useActions, useValues } from 'kea'
import { useCallback, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconPlay } from '@posthog/icons'
import { Button, Skeleton, Spinner, Switch } from '@posthog/quill'

import { dayjs } from 'lib/dayjs'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import { getHogsV1FileReadUrl } from './generated/api'
import type { HogRoutineApi, RoutineDetailsApi } from './generated/api.schemas'
import { hogFileContentLogic } from './hogFileContentLogic'
import { hogFilePath } from './hogFileData'
import { hogRoutineLogic } from './hogRoutineLogic'
import { readRunOutput, routineSteps, runResultPrefix } from './hogRoutineSteps'
import { type HogSectionProps, hogUrl } from './hogSections'
import { variantName } from './hogWorkState'
import { useHogHeaderActions } from './useHogHeaderActions'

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

function runBlockedReason(details: RoutineDetailsApi, routine: HogRoutineApi): string | null {
    if (!details.enabled) {
        return 'Turn this routine on to run it.'
    }
    if (!details.manual_run_allowed) {
        return 'Only scheduled or manual routines can run on request. Change its trigger in Workflows.'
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
    const logic = hogFileContentLogic({
        url: getHogsV1FileReadUrl(String(project), hog, hogFilePath(path)),
        path,
        whole: true,
    })
    const { content, contentError } = useValues(logic)
    const { loadHogFileContent } = useActions(logic)
    if (contentError) {
        return (
            <p className="HogsSectionIntro" role="alert">
                Could not load the output of this run.{' '}
                <Button size="xs" variant="link-muted" onClick={() => loadHogFileContent()}>
                    Retry
                </Button>
            </p>
        )
    }
    if (!content) {
        return (
            <div className="HogsRoutineSkeleton" role="status" aria-label="Loading output">
                <Skeleton className="h-3 w-4/5" />
                <Skeleton className="h-3 w-3/5" />
                <Skeleton className="h-3 w-2/3" />
            </div>
        )
    }
    const view = readRunOutput(content.text ?? '', path.endsWith('.md'))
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

export function HogRoutinePage(props: HogSectionProps & { routine: HogRoutineApi }): JSX.Element {
    const { routine, project, hog } = props
    const header = useHogHeaderActions()
    const logic = hogRoutineLogic({ project, hog, routine })
    const {
        details,
        detailsError,
        flow,
        flowFailed,
        connectors,
        files,
        history,
        historyError,
        failure,
        receipt,
        busy,
    } = useValues(logic)
    const { runRoutine, toggleRoutine, retryRoutine, loadRoutineFlow } = useActions(logic)
    const [open, setOpen] = useState<string | null>(null)
    const [fullPrompt, setFullPrompt] = useState(false)
    const [clipped, setClipped] = useState(false)
    const measure = useCallback((node: HTMLElement | null) => {
        if (node) {
            setClipped(node.scrollHeight > node.clientHeight + 1)
        }
    }, [])

    const steps = routineSteps(flow?.actions, details?.trigger || routine.trigger, connectors)
    const blocked = details ? runBlockedReason(details, routine) : null
    const alert = failure || detailsError || historyError
    const outputFor = (runId: string): string | undefined => {
        const paths = files.filter((path) => path.startsWith(runResultPrefix(routine.external_id, runId)))
        return paths.find((path) => path.endsWith('.md')) ?? paths[0]
    }

    return (
        <article className="HogsSection HogsKnowledge HogsRoutine" data-section="routine">
            {header &&
                details &&
                createPortal(
                    <Button
                        variant="outline"
                        data-attr="hogs-routine-run"
                        disabled={busy}
                        disabledReason={blocked ?? undefined}
                        onClick={runRoutine}
                    >
                        <IconPlay /> Run now
                    </Button>,
                    header
                )}
            <div className="HogsRoutine__status">
                {details ? (
                    <Switch
                        size="sm"
                        checked={details.enabled}
                        disabled={busy}
                        data-attr="hogs-routine-toggle"
                        onCheckedChange={toggleRoutine}
                    >
                        {details.enabled ? 'On' : 'Off'}
                    </Switch>
                ) : (
                    <Skeleton className="h-4 w-14" />
                )}
                {blocked && <span className="HogsRoutine__blocked">{blocked}</span>}
                <Link subtle className="HogsRoutine__open" to={urls.workflow(routine.external_id, 'workflow')}>
                    Open in Workflows
                </Link>
            </div>

            <section>
                <h3 className="HogsKnowledgeLabel">What it does</h3>
                {flowFailed ? (
                    <p className="HogsSectionIntro" role="alert">
                        Could not load the steps of this routine.{' '}
                        <Button size="xs" variant="link-muted" onClick={() => loadRoutineFlow()}>
                            Retry
                        </Button>
                    </p>
                ) : !flow ? (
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
                <h3 className="HogsKnowledgeLabel">
                    Recent runs {history.length > 0 && <small>{history.length}</small>}
                </h3>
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
            {alert && (
                <p role="alert" className="text-danger">
                    {alert}{' '}
                    <Button size="sm" variant="link-muted" onClick={retryRoutine}>
                        Retry
                    </Button>
                </p>
            )}
        </article>
    )
}
