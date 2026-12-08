import './hogWork.scss'
import './chatResources.scss'

import { useActions, useAsyncActions, useValues } from 'kea'
import { useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconMessage, IconStopFilled, IconTrash } from '@posthog/icons'
import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Chip,
    Textarea,
} from '@posthog/quill'

import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'

import { modelCatalogueLogic } from 'products/posthog_ai/frontend/api/logics'
import { QuillAssistantBubble, QuillHumanBubble } from 'products/posthog_ai/frontend/api/primitives'

import { ChatAttachment } from './ChatAttachment'
import { splitUserText } from './chatMarkdown'
import { hogsV1TaskMessage } from './generated/api'
import type { HogCommandApi, HogTaskApi, HogTaskAttemptApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogComposerFrame } from './HogComposerFrame'
import { HogDecisionOption } from './HogDecisionOption'
import { hogLogic } from './hogLogic'
import { actionName } from './hogPermissionValues'
import { hogRunsLogic } from './hogRunsLogic'
import { type HogSectionProps, hogUrl } from './hogSections'
import { hogSettingsLogic } from './hogSettingsLogic'
import { HogTaskAttempt } from './HogTaskAttempt'
import { HogTaskMark } from './HogTaskMark'
import { HogTaskReply } from './HogTaskReply'
import { HogTime } from './HogTime'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'
import { groupedReviews, heldOutcome, movedByPerson, variantName } from './hogWorkState'
import { failureMessage, sentText } from './replica'
import { useHogComposerSlot, useHogHeaderActions } from './useHogHeaderActions'

function attemptOrder(a: HogTaskAttemptApi, b: HogTaskAttemptApi): number {
    return Date.parse(a.started_at ?? '') - Date.parse(b.started_at ?? '') || a.id.localeCompare(b.id)
}

export function HogTaskDetail(props: HogSectionProps & { task: HogTaskApi }): JSX.Element {
    const { task } = props
    const { state, liveTasks } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    const { openSettings } = useActions(hogSettingsLogic({ project: props.project, hog: props.hog }))
    const relatives = (state?.tasks ?? []).filter((t) => t.id === task.parent || t.parent === task.id)

    const commandLogic = hogCommandLogic({ project: props.project, hog: props.hog, intent: 'task' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [text, setText] = useState('')
    const [draft, setDraft] = useState(task.draft ?? '')
    const [always, setAlways] = useState(false)
    const [failure, setFailure] = useState('')
    const [sending, setSending] = useState(false)
    const pendingFollowup = useRef<{ key: string; id: string } | null>(null)
    const [confirmingDelete, setConfirmingDelete] = useState(false)
    const footer = useHogComposerSlot()
    const runsLogic = hogRunsLogic({
        project: props.project,
        hog: props.hog,
        item: task.id,
        revision: task.updated_at,
    })
    const { runs, runsError } = useValues(runsLogic)
    const { loadHogRuns } = useActions(runsLogic)
    const runsLoading = !runs && !runsError
    const taskLive = liveTasks.has(task.id)
    const ran = Boolean(runs?.attempts.length)
    const canStop = taskLive && !text.trim()
    const review = { task: task.id, expected_review: task.review_version }
    const hold = task.column === 'NeedsYou' && !task.input_question
    const budgetHeld = hold && !!task.budget_blocked && !task.action && !task.review_before_start
    const question = task.input_question?.trim()
    const outcome =
        state && task.assignment !== 'Human' && !task.review_before_start ? heldOutcome(state, task) : 'waiting'
    const ended = outcome !== 'waiting' && !budgetHeld
    const canSendBack = hold && !ended && ran && task.assignment !== 'Human'
    const rerunning = ran && (taskLive || task.column === 'InProgress')
    const shownResult = ended || rerunning || budgetHeld ? undefined : task.result
    const failureText = stripMarkdown(task.result ?? '').trim() || 'The run failed before it finished.'
    const earlier =
        ended && state
            ? (groupedReviews(state)
                  .find((g) => g.tasks.some((t) => t.id === task.id))
                  ?.tasks.filter((t) => t.id !== task.id) ?? [])
            : []
    const { catalogue } = useValues(modelCatalogueLogic)
    const modelName = task.model
        ? (catalogue.find((option) => option.model === task.model)?.display_name ?? task.model)
        : 'Default model'
    const request = splitUserText(sentText(task.instructions || task.title))
    const queuedTask = task.column === 'Todo' && task.queued
    const settle = async (command: HogCommandApi): Promise<void> => {
        if (!(await run(command))) {
            return
        }
        for (const t of earlier) {
            const done = await run({
                kind: 'Approve',
                task: t.id,
                expected_review: t.review_version,
                edited_draft: null,
                always: false,
                rule_id: crypto.randomUUID(),
            })
            if (!done) {
                return
            }
        }
    }
    const send = async (): Promise<void> => {
        if (!text.trim() || sending) {
            return
        }
        setSending(true)
        setFailure('')
        try {
            if (queuedTask) {
                if (
                    !(await run({
                        kind: 'StartTaskWithInput',
                        task: task.id,
                        message: text.trim(),
                        model: task.model ?? null,
                    }))
                ) {
                    return
                }
            } else {
                const key = JSON.stringify([props.project, props.hog, task.id, text.trim()])
                if (pendingFollowup.current?.key !== key) {
                    pendingFollowup.current = { key, id: crypto.randomUUID() }
                }
                await hogsV1TaskMessage(String(props.project), props.hog, task.id, {
                    text: text.trim(),
                    id: pendingFollowup.current.id,
                })
                pendingFollowup.current = null
            }
            setText('')
            loadHogRuns()
        } catch (err) {
            setFailure(failureMessage(err, 'Could not send your message to this task. Try again.'))
        } finally {
            setSending(false)
        }
    }
    const composer = (
        <div className="HogsSectionComposer HogsChatComposer">
            <HogComposerFrame
                value={text}
                onChange={setText}
                onSubmit={() => void send()}
                busy={sending || busy}
                submitLabel={queuedTask ? 'Start with message' : 'Send message'}
                placeholder={
                    queuedTask
                        ? 'Start this task with a message'
                        : question
                          ? 'Answer the agent'
                          : 'Message about this task'
                }
                stop={
                    canStop ? (
                        <Button
                            variant="secondary"
                            size="icon"
                            aria-label="Stop task"
                            tooltip="Stop task"
                            disabled={busy}
                            onClick={() => void run({ kind: 'CancelRun', task: task.id })}
                        >
                            <IconStopFilled className="size-2.5" />
                        </Button>
                    ) : undefined
                }
                chips={
                    <Chip className="max-w-full">
                        <span className="truncate">Task · {task.title}</span>
                    </Chip>
                }
                meta={
                    <Button
                        type="button"
                        size="sm"
                        className="HogsTaskModel"
                        disabledReason="The model is set when the task is created"
                    >
                        {modelName}
                    </Button>
                }
                controls={
                    <>
                        {canSendBack && (
                            <Button
                                size="sm"
                                disabled={!text.trim() || busy}
                                onClick={async () => {
                                    if (await run({ kind: 'SendBack', ...review, note: text.trim() })) {
                                        setText('')
                                    }
                                }}
                            >
                                Send back
                            </Button>
                        )}
                    </>
                }
            />
        </div>
    )
    const header = useHogHeaderActions()
    const deciding = hold || queuedTask
    const editDraft = !!task.draft && hold
    const alwaysAction = hold ? task.action : null
    const shownDraft = task.draft && !hold ? task.draft : null
    const askedSeparately = !!question && question !== task.result?.trim()
    const approve = (): Promise<void> =>
        settle({
            kind: 'Approve',
            ...review,
            edited_draft: task.draft ? draft : null,
            always,
            rule_id: crypto.randomUUID(),
        })
    const retry = (): Promise<void> => settle({ kind: 'SendBack', ...review, note: '' })
    const decisionAsk = !hold
        ? 'This task is waiting in To do.'
        : task.action
          ? 'The agent needs your OK before it does this.'
          : task.review_before_start
            ? task.parent
                ? 'This follow-up starts once you approve it.'
                : 'This task starts once you approve it.'
            : budgetHeld
              ? task.result || 'The weekly budget is used.'
              : outcome === 'failed'
                ? failureText
                : outcome === 'stopped'
                  ? 'You stopped this run before it finished.'
                  : task.assignment === 'Human'
                    ? 'This step is yours. Mark it done when you finish.'
                    : state && movedByPerson(state, task)
                      ? 'You moved this task here.'
                      : 'The agent finished this task and wants you to check it.'
    const decisionOptions: { label: string; hint: string; onClick: () => void }[] = !hold
        ? [
              {
                  label: 'Start now',
                  hint: 'The task skips the queue.',
                  onClick: () => void run({ kind: 'StartTask', task: task.id }),
              },
          ]
        : task.action
          ? [{ label: task.action.label, hint: 'The agent does this now.', onClick: () => void approve() }]
          : task.review_before_start
            ? [
                  {
                      label: 'Approve start',
                      hint: task.parent ? 'The follow-up starts now.' : 'The task starts now.',
                      onClick: () => void approve(),
                  },
                  {
                      label: 'Decline',
                      hint: task.parent ? 'The follow-up does not start.' : 'The task does not start.',
                      onClick: () => void run({ kind: 'DeclineFollowUp', ...review }),
                  },
              ]
            : budgetHeld
              ? [
                    {
                        label: 'Try again',
                        hint: 'The task starts if this week’s budget allows it.',
                        onClick: () => void retry(),
                    },
                    {
                        label: 'Change budget',
                        hint: 'Open the weekly budget in Hog settings.',
                        onClick: () => openSettings('budget'),
                    },
                ]
              : ended
                ? [
                      { label: 'Try again', hint: 'The agent runs the task again.', onClick: () => void retry() },
                      {
                          label: 'Dismiss',
                          hint: earlier.length
                              ? `Close this run and ${earlier.length} earlier ${earlier.length === 1 ? 'attempt' : 'attempts'}.`
                              : 'Close this run without trying again.',
                          onClick: () => void approve(),
                      },
                  ]
                : [
                      ...(variantName(task.assignment) === 'Routine'
                          ? [{ label: 'Try again', hint: 'The routine runs again.', onClick: () => void retry() }]
                          : []),
                      {
                          label: 'Mark done',
                          hint:
                              task.assignment === 'Human'
                                  ? 'The agent continues from here.'
                                  : 'The task moves to Done.',
                          onClick: () => void approve(),
                      },
                  ]
    return (
        <section className="HogsWorkDetail HogsTaskDetail">
            {header &&
                createPortal(
                    <Button
                        size="icon"
                        aria-label="Delete task"
                        tooltip="Delete task"
                        disabled={busy}
                        onClick={() => setConfirmingDelete(true)}
                    >
                        <IconTrash />
                    </Button>,
                    header
                )}
            <AlertDialog open={confirmingDelete} onOpenChange={setConfirmingDelete}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Delete this task?</AlertDialogTitle>
                        <AlertDialogDescription>
                            This removes the task and its result from this Hog. You cannot undo this.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                        <AlertDialogClose
                            render={<Button variant="destructive-outline" />}
                            onClick={async () => {
                                if (await run({ kind: 'DeleteTask', task: task.id })) {
                                    props.onItem(null)
                                }
                            }}
                        >
                            Delete
                        </AlertDialogClose>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
            <div className="HogsTaskTurn">
                {request.body && (
                    <QuillHumanBubble>
                        <LazyLemonMarkdown disableImages="all" disableMentions>
                            {request.body}
                        </LazyLemonMarkdown>
                    </QuillHumanBubble>
                )}
                {request.attachments.length > 0 && (
                    <div className="HogsChatAttachments">
                        {request.attachments.map((path) => (
                            <ChatAttachment key={path} hog={props.hog} path={path} />
                        ))}
                    </div>
                )}
                <p className="HogsTaskTurn__meta HogsTaskTurn__meta--end">
                    <HogTime time={task.created_at} />
                </p>
            </div>
            {[...(runs?.attempts ?? [])].sort(attemptOrder).map((attempt) => (
                <HogTaskAttempt
                    key={attempt.id}
                    project={props.project}
                    hog={props.hog}
                    attempt={attempt}
                    result={rerunning ? null : task.result}
                    taskLive={taskLive}
                />
            ))}
            {runsLoading && <HogTranscriptSkeleton label="Loading runs" />}
            {shownResult && (
                <QuillAssistantBubble>
                    <HogTaskReply text={shownResult} />
                </QuillAssistantBubble>
            )}
            {relatives.length > 0 && (
                <ul className="HogsChatResource" aria-label="Related work">
                    {relatives.map((t) => (
                        <li key={t.id}>
                            <LinkPrimitive
                                to={hogUrl(
                                    props.hog,
                                    t.assignment === 'ChatAnswer' ? 'chat' : 'tasks',
                                    t.assignment === 'ChatAnswer' ? t.from_thread : t.id
                                )}
                            >
                                <HogTaskMark state={t.column} />
                                <span className="HogsChatResource__type">
                                    {t.id === task.parent ? 'Parent task' : 'Subtask'}
                                </span>
                                <span className="HogsChatResource__text">{t.title}</span>
                            </LinkPrimitive>
                        </li>
                    ))}
                </ul>
            )}
            {question && (
                <>
                    {askedSeparately && (
                        <QuillAssistantBubble>
                            <HogTaskReply text={question} />
                        </QuillAssistantBubble>
                    )}
                    <p className="HogsTaskHint">
                        <IconMessage />
                        The agent is waiting for your answer. Reply in the message box below.
                    </p>
                </>
            )}
            {deciding && (
                <section className="HogsDecision" aria-label="Your call">
                    <span className="HogsDecision__eyebrow">Your call</span>
                    <p className="HogsDecision__question">{decisionAsk}</p>
                    {editDraft && (
                        <Textarea
                            aria-label="Draft for your review"
                            value={draft}
                            onChange={(e) => setDraft(e.target.value)}
                        />
                    )}
                    {alwaysAction && (
                        <label className="HogsDecision__always">
                            <input
                                type="checkbox"
                                data-attr="hogs-task-always-allow"
                                checked={always}
                                onChange={(e) => setAlways(e.target.checked)}
                            />
                            <span>
                                Always allow {actionName(alwaysAction.kind)}
                                <small>
                                    Sets this to Allow in Permissions for every action of this kind, not only this one.
                                </small>
                            </span>
                        </label>
                    )}
                    <div className="HogsDecision__options">
                        {decisionOptions.map((option, index) => (
                            <HogDecisionOption key={option.label} {...option} primary={index === 0} disabled={busy} />
                        ))}
                    </div>
                </section>
            )}
            {shownDraft && (
                <QuillAssistantBubble>
                    <HogTaskReply text={shownDraft} />
                </QuillAssistantBubble>
            )}
            {footer ? createPortal(composer, footer) : composer}
            {runsError && (
                <Callout tone="destructive" role="alert">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>Could not load the runs for this task.</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button size="sm" variant="outline" onClick={() => loadHogRuns()}>
                            Retry
                        </Button>
                    </CalloutActions>
                </Callout>
            )}
            {(error || failure) && <p role="alert">{error || failure}</p>}
        </section>
    )
}
