import './hogChatEvent.scss'

import { Fragment, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'

import { IconCheck, IconMinus } from '@posthog/icons'
import {
    Button,
    type ButtonProps,
    Input,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Textarea,
} from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantBubble, QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import type {
    EmphasisEnumApi,
    HogChatModelApi,
    HogCommandApi,
    HogNeedApi,
    HogNeedOptionApi,
    HogTopicStateApi,
} from './generated/api.schemas'
import { HogButtonCard } from './HogButtonCard'
import { HogChatTasks } from './HogChatTasks'
import { HogClampText } from './HogClampText'
import type { HogNeedAnswer } from './hogNeedAnswer'
import { HogShowDetails } from './HogShowDetails'

const MESSAGE_ONLY = new Set(['change_live', 'change_retry', 'budget', 'scout', 'goal_offer'])

const WRAP = 'h-auto min-h-6 max-w-full shrink whitespace-normal text-start [overflow-wrap:anywhere]'

const VARIANTS = {
    primary: 'primary',
    default: 'outline',
    quiet: 'link-muted',
} as const satisfies Record<EmphasisEnumApi, ButtonProps['variant']>

function submitLabel(option: HogNeedOptionApi): string {
    switch (option.input) {
        case 'model':
            return 'Retry'
        case 'draft':
            return 'Approve'
        case 'repository':
            return 'Use repository'
        default:
            return option.label
    }
}

function plain(text: string): string {
    return text.replace(/`|\*\*/g, '')
}

function value(option: HogNeedOptionApi, text: string): Partial<Extract<HogCommandApi, { kind: 'ResolveNeed' }>> {
    switch (option.input) {
        case 'amount':
            return { weekly_usd: Number(text) }
        case 'model':
            return { model: text }
        case 'note':
        case 'draft':
        case 'repository':
            return { text }
        default:
            return {}
    }
}

export function HogChatNeed({
    hog,
    need,
    state,
    live,
    models,
    busy,
    error,
    outcome,
    title,
    detail,
    replying,
    typed,
    bare,
    answer,
    onCommand,
    onReply,
}: {
    hog: string
    need: HogNeedApi
    state: HogTopicStateApi
    live: ReadonlySet<string>
    models: HogChatModelApi[]
    busy: boolean
    error?: string | null
    outcome?: string
    title?: string
    detail?: string
    replying: boolean
    typed?: boolean
    bare?: boolean
    answer?: HogNeedAnswer
    onCommand: (command: HogCommandApi) => void
    onReply: () => void
}): JSX.Element {
    const [chosen, setChosen] = useState<string>()
    const [form, setForm] = useState<HogNeedOptionApi>()
    const [text, setText] = useState('')
    const [cut, setCut] = useState(false)
    const card = useRef<HTMLDivElement>(null)
    const headline = useRef<HTMLParagraphElement>(null)
    const id = useId()
    useEffect(() => {
        if (!replying) {
            return
        }
        let frame = requestAnimationFrame(() => {
            frame = requestAnimationFrame(() => {
                const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches
                card.current?.scrollIntoView({ block: 'nearest', behavior: still ? 'auto' : 'smooth' })
            })
        })
        return () => cancelAnimationFrame(frame)
    }, [replying])
    const task = state.tasks.find((row) => row.id === need.source)
    const step = need.kind === 'goal_check' ? state.goal_findings?.[need.source]?.idea?.step : undefined
    const subject = title ?? step
    const heading = subject ?? need.question.split('\n', 1)[0]
    useLayoutEffect(() => {
        const element = headline.current
        if (!element) {
            return
        }
        const measure = (): void => setCut(element.scrollHeight > element.clientHeight + 1)
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(element)
        return () => observer.disconnect()
    }, [heading, need.status])
    if (need.status !== 'open') {
        const resolved = need.status === 'resolved'
        const { resolution } = need
        const followed =
            resolution?.task_column && resolution.task_column !== 'Done'
                ? state.tasks.find((row) => row.id === resolution.task_id)
                : undefined
        const messageOnly = !!resolution?.message && MESSAGE_ONLY.has(need.kind)
        const status = resolution?.message ?? outcome ?? (resolved ? 'Answered.' : 'This no longer needs a reply.')
        const statusBelowAnswer = !!answer?.message && !messageOnly
        if (need.kind === 'goal_offer' && resolved && resolution?.message) {
            return (
                <div className="HogsChatProposal--resolved" data-attr="hogs-need-done">
                    <div className="HogsChatProposal__resolved">
                        <IconCheck aria-hidden />
                        <HogClampText
                            text={heading}
                            lines={1}
                            className="HogsChatNeed__question"
                            attr="hogs-goal-offer-more"
                        />
                    </div>
                    <QuillAssistantBubble>
                        <QuillAssistantMarkdown content={resolution.message} id={`${id}-recap`} />
                    </QuillAssistantBubble>
                </div>
            )
        }
        return (
            <div className="HogsChatProposal--resolved" data-attr="hogs-need-done">
                <p className="HogsChatProposal__resolved">
                    {resolved ? <IconCheck aria-hidden /> : <IconMinus aria-hidden />}
                    <span className="HogsChatNeed__lines">
                        {!messageOnly && <span className="HogsChatNeed__question">{heading}</span>}
                        {answer?.text && !statusBelowAnswer && (
                            <span className="HogsChatNeed__answer">{answer.text}</span>
                        )}
                        {!statusBelowAnswer && (
                            <span className={need.kind === 'goal_offer' ? 'whitespace-pre-line' : undefined}>
                                {status}
                            </span>
                        )}
                    </span>
                </p>
                {followed && <HogChatTasks hog={hog} tasks={[followed]} live={live} state={state} />}
            </div>
        )
    }
    const details = need.details?.trim() || (need.kind === 'review' ? (task?.draft?.trim() ?? '') : '')
    const body = [!subject && cut ? heading : '', details].filter(Boolean).join('\n\n')
    const editing = form?.input === 'draft'
    const naming = form?.input === 'repository'
    const resolve = (option: HogNeedOptionApi, extra = {}): void => {
        setChosen(option.id)
        onCommand({ kind: 'ResolveNeed', need_id: need.id, option: option.id, ...extra })
    }
    const open = (option: HogNeedOptionApi): void => {
        setText(option.default_text ?? '')
        setForm(option)
    }
    const filled = form?.input === 'amount' ? Number(text) > 0 : text.trim().length > 0
    const ready = filled || form?.input === 'note'
    const change = ['change_live', 'change_retry'].includes(need.kind) ? state.goal_proposals?.[need.source] : undefined
    const pullRequest = need.kind === 'change_live' ? change?.build_result?.pr_url : undefined
    const note = detail ?? (need.kind === 'change_retry' ? change?.build_result?.reason : undefined)
    const stepLine = need.kind === 'change_retry' ? change?.step : undefined
    const shown = need.options.filter((option) => !(typed && option.input === 'text'))
    const options = [
        ...shown.filter((option) => option.emphasis !== 'quiet'),
        ...shown.filter((option) => option.emphasis === 'quiet'),
    ]
    return (
        <div
            ref={card}
            className="HogsNeed"
            role="group"
            aria-labelledby={`${id}-question`}
            data-attr={`hogs-need-${need.kind}`}
        >
            <div className="HogsNeed__text">
                {pullRequest && (
                    <p className="HogsNeed__detail">
                        The change is ready for review.{' '}
                        <Link to={pullRequest} target="_blank" data-attr="hogs-need-pull-request">
                            Open pull request
                        </Link>
                    </p>
                )}
                {subject && !bare ? (
                    <HogClampText
                        text={plain(heading)}
                        lines={3}
                        id={`${id}-question`}
                        className="HogsNeed__question"
                        attr="hogs-need-more"
                    />
                ) : (
                    <p
                        ref={headline}
                        id={`${id}-question`}
                        className={bare ? 'HogsNeed__question HogsNeed__question--full' : 'HogsNeed__question'}
                    >
                        {plain(heading)}
                    </p>
                )}
                {stepLine && <p className="HogsNeed__detail HogsNeed__detail--line">{stepLine}</p>}
                {note && <p className="HogsNeed__detail">{note}</p>}
                {body && !editing && !bare && (
                    <HogShowDetails attr="hogs-need-details">
                        <QuillAssistantMarkdown content={body} id={`${id}-body`} />
                    </HogShowDetails>
                )}
            </div>
            {!form && (
                <div className="HogsNeed__actions">
                    {options.map((option) => {
                        const { label, hint } = option
                        const variant = VARIANTS[option.emphasis]
                        const className = option.emphasis === 'quiet' ? `${WRAP} HogsNeed__quiet` : WRAP
                        const button = option.href ? (
                            <Button
                                size="sm"
                                variant={variant}
                                className={className}
                                nativeButton={false}
                                render={<LinkPrimitive to={option.href} target="_blank" />}
                            >
                                {label}
                            </Button>
                        ) : option.input === 'text' ? (
                            <Button
                                size="sm"
                                variant={replying ? 'secondary' : variant}
                                className={className}
                                aria-pressed={replying}
                                data-attr="hogs-need-reply"
                                onClick={onReply}
                            >
                                {label}
                            </Button>
                        ) : (
                            <Button
                                size="sm"
                                variant={variant}
                                className={className}
                                loading={busy && chosen === option.id}
                                disabled={busy}
                                data-attr={`hogs-need-option-${option.id}`}
                                onClick={() => (option.input ? open(option) : resolve(option))}
                            >
                                {label}
                            </Button>
                        )
                        return hint ? (
                            <HogButtonCard key={option.id} card={hint}>
                                {button}
                            </HogButtonCard>
                        ) : (
                            <Fragment key={option.id}>{button}</Fragment>
                        )
                    })}
                </div>
            )}
            {form && (
                <form
                    className="HogsNeed__form"
                    data-wide={editing || undefined}
                    onSubmit={(event) => {
                        event.preventDefault()
                        if (ready) {
                            resolve(form, value(form, text.trim()))
                        }
                    }}
                >
                    {form.input === 'amount' ? (
                        <InputGroup className="HogsNeed__field">
                            <InputGroupAddon>
                                <InputGroupText>$</InputGroupText>
                            </InputGroupAddon>
                            <InputGroupInput
                                autoFocus
                                type="number"
                                min={1}
                                step="any"
                                inputMode="decimal"
                                aria-label="New weekly budget in US dollars"
                                placeholder="Weekly budget"
                                value={text}
                                onChange={(event) => setText(event.target.value)}
                            />
                        </InputGroup>
                    ) : form.input === 'model' ? (
                        <Select
                            items={models.map((model) => ({ value: model.model, label: model.display_name }))}
                            value={text || null}
                            onValueChange={(model) => setText(String(model ?? ''))}
                        >
                            <SelectTrigger className="HogsNeed__field" aria-label="Model">
                                <SelectValue placeholder="Choose a model" />
                            </SelectTrigger>
                            <SelectContent>
                                {models.map((model) => (
                                    <SelectItem key={model.model} value={model.model}>
                                        {model.display_name}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    ) : editing ? (
                        <Textarea
                            autoFocus
                            className="HogsNeed__field"
                            aria-label="Edited draft"
                            rows={4}
                            value={text}
                            onChange={(event) => setText(event.target.value)}
                        />
                    ) : (
                        <Input
                            autoFocus
                            size="sm"
                            className="HogsNeed__field"
                            aria-label={naming ? 'Repository' : 'What should change'}
                            placeholder={naming ? 'owner/repository' : 'What should change? (optional)'}
                            value={text}
                            onChange={(event) => setText(event.target.value)}
                        />
                    )}
                    <Button
                        size="sm"
                        type="submit"
                        variant="outline"
                        loading={busy && chosen === form.id}
                        disabled={busy || !ready}
                    >
                        {submitLabel(form)}
                    </Button>
                    <Button size="sm" variant="link-muted" type="button" onClick={() => setForm(undefined)}>
                        Cancel
                    </Button>
                </form>
            )}
            {error && chosen !== undefined && !busy && (
                <p className="HogsNeed__error" role="alert">
                    {error}
                </p>
            )}
        </div>
    )
}
