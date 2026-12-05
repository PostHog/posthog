import './hogWork.scss'
import './hogReports.scss'

import { useActions } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconGitBranch, IconLetter, IconSearch, IconChevronRight, IconPlus } from '@posthog/icons'
import { Button, Switch } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'
import { signalsScoutConfigUpdate } from 'products/signals/frontend/generated/api'

import { HogComposerFrame } from './HogChatComposer'
import { HogFloat } from './HogFloat'
import { HogListSkeleton } from './HogListSkeleton'
import { HogNotFound } from './HogNotFound'
import { HogRoutinePage } from './HogRoutinePage'
import { hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { Scout, WorkProps, useWorkState, variantName } from './hogWorkState'
import { failureMessage } from './replica'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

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
                            setError(failureMessage(e, 'Could not update the scout. Try again.'))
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
        return <HogListSkeleton label="Loading routines" rows={4} />
    }
    const routines = (state.topic.routines ?? []).filter((r) => r.backend === 'posthog')
    const routine = routines.find((r) => r.id === props.item)
    const scout = state.scouts?.find((s) => s.id === props.item)
    if (routine) {
        return <HogRoutinePage {...props} key={routine.id} routine={routine} />
    }
    if (scout) {
        return <ScoutPage {...props} key={scout.id} scout={scout} />
    }
    if (props.item === 'new') {
        return <NewRoutine {...props} />
    }
    if (props.item) {
        return (
            <HogNotFound
                title="Routine not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to routines"
                onAction={() => props.onItem(null)}
            />
        )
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
