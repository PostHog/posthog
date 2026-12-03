import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useRef, useState } from 'react'

import { IconChevronRight, IconLightBulb, IconShield, IconTarget, IconTrash } from '@posthog/icons'
import { Button, Switch, Textarea } from '@posthog/quill'

import { dayjs } from 'lib/dayjs'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { HogFloat } from './HogFloat'
import { Fact, Goal, HogContext, HogSectionProps, currentFacts, hogUrl } from './hogSections'
import { useHogCommand } from './useHogCommand'

function progressLabel({ progress }: Goal): string {
    if (!progress) {
        return 'Not measured yet'
    }
    if ('Target' in progress) {
        const { current, target, unit } = progress.Target
        return `Target · ${current} of ${target} ${unit}`
    }
    const { current, low, high, unit } = progress.Guardrail
    return `Guardrail · ${current} ${unit}, keep within ${low}–${high}`
}

function goalOnTrack({ progress }: Goal): boolean {
    if (!progress) {
        return false
    }
    if ('Target' in progress) {
        return progress.Target.target !== 0 && progress.Target.current / progress.Target.target >= 0.5
    }
    const { current, low, high } = progress.Guardrail
    return current >= low && current <= high
}

function GoalProgress({ goal, hog }: { goal: Goal; hog: string }): JSX.Element {
    const value = goal.progress
    if (!value) {
        return (
            <article className="HogsCard">
                <h3>Not measured yet</h3>
                <p>Ask the agent how to measure this goal.</p>
                <Link
                    to={hogUrl(hog) + '?draft=' + encodeURIComponent(`Suggest how to measure the goal "${goal.text}"`)}
                >
                    Suggest a measure
                </Link>
            </article>
        )
    }
    const target = 'Target' in value
    const current = target ? value.Target.current : value.Guardrail.current
    const min = target ? 0 : Math.min(0, value.Guardrail.low, current)
    const max = target ? value.Target.target : Math.max(current, value.Guardrail.high)
    const ratio = max === min ? 0 : Math.min(1, Math.max(0, (current - min) / (max - min)))
    const onTrack = goalOnTrack(goal)
    return (
        <article className="HogsCard">
            <div className="HogsRecord">
                <strong>
                    {target
                        ? `${current} of ${value.Target.target} ${value.Target.unit}`
                        : `${current} ${value.Guardrail.unit}`}
                </strong>
                <span className="HogsGoalStatus" data-status={onTrack ? 'on' : 'off'}>
                    {onTrack ? 'On track' : 'Behind'}
                </span>
            </div>
            {target ? (
                <progress className="HogsGoalTrack" aria-label="Goal progress" value={ratio} max={1} />
            ) : (
                <svg width="100%" height="12" role="img" aria-label={progressLabel(goal)}>
                    <rect y="4" width="100%" height="4" rx="2" fill="var(--color-bg-fill-secondary)" />
                    <rect
                        y="4"
                        height="4"
                        rx="2"
                        fill="var(--color-bg-fill-success-secondary)"
                        x={`${(100 * (value.Guardrail.low - min)) / Math.max(Number.EPSILON, max - min)}%`}
                        width={`${(100 * (value.Guardrail.high - value.Guardrail.low)) / Math.max(Number.EPSILON, max - min)}%`}
                    />
                    <line
                        x1={`${ratio * 100}%`}
                        x2={`${ratio * 100}%`}
                        y1="1"
                        y2="11"
                        stroke="var(--color-text-primary)"
                        strokeWidth="3"
                    />
                </svg>
            )}
        </article>
    )
}

const creditWords: Record<string, string> = { 'Topic agent': 'This Hog', 'topic chat': 'chat', topic: 'Hog' }

function factCredit(fact: Fact): string {
    return [
        creditWords[fact.provenance.author] ?? fact.provenance.author,
        creditWords[fact.provenance.via] ?? fact.provenance.via,
        dayjs(fact.provenance.at).fromNow(),
    ]
        .filter(Boolean)
        .join(' · ')
}

export function HogKnowledge({
    context,
    section,
    project,
    hog,
    item,
    onItem,
}: HogSectionProps & { context: HogContext; section: 'mission' | 'facts' | 'rules' }): JSX.Element {
    const [editing, setEditingState] = useState(false)
    const editButton = useRef<HTMLButtonElement>(null)
    const setEditing = (value: boolean): void => {
        setEditingState(value)
        if (!value) {
            requestAnimationFrame(() => editButton.current?.focus())
        }
    }
    const [mission, setMission] = useState('')
    const { run, busy, error } = useHogCommand(project, hog)
    const { topic } = context
    const goals = topic.goals ?? []
    const facts = currentFacts(context).sort((a, b) => b.provenance.at.localeCompare(a.provenance.at))
    const rules = topic.rules ?? []
    const askGoal = hogUrl(hog) + '?draft=' + encodeURIComponent('Add a goal for this Hog: ')
    const goal = goals.find((g) => g.id === item)
    const fact = topic.facts?.find((f) => f.id === item)
    const sourceThread = fact?.provenance.thread
        ? context.threads.find((t) => t.id === fact.provenance.thread)
        : undefined
    const evidence = sourceThread?.messages.find((m) => m.author === fact?.provenance.author)
    const rule = rules.find((r) => r.id === item)
    const removed =
        section === 'facts'
            ? Object.values(context.removed_facts ?? {})
            : Object.values(context.removed_rules ?? {}).map(([, , r]) => r)
    return (
        <div className="HogsSection HogsKnowledge" data-section={section}>
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {section === 'mission' &&
                (goal ? (
                    <>
                        <h2>{goal.text}</h2>
                        <h3>Progress</h3>
                        <GoalProgress goal={goal} hog={hog} />
                    </>
                ) : (
                    <>
                        <div className="HogsSection__title">
                            <h2>Mission</h2>
                            {!editing && (
                                <Button
                                    ref={editButton}
                                    size="sm"
                                    variant="outline"
                                    aria-label="Edit mission"
                                    onClick={() => {
                                        setMission(topic.mission)
                                        setEditing(true)
                                    }}
                                >
                                    Edit
                                </Button>
                            )}
                        </div>
                        <article className="HogsCard">
                            {editing ? (
                                <form
                                    onSubmit={async (event) => {
                                        event.preventDefault()
                                        if (await run({ kind: 'SetMission', mission: mission.trim() })) {
                                            setEditing(false)
                                        }
                                    }}
                                >
                                    <Textarea
                                        autoFocus
                                        aria-label="Mission"
                                        value={mission}
                                        onChange={(e) => setMission(e.target.value)}
                                        onKeyDown={(e) => {
                                            if (e.key === 'Escape') {
                                                e.preventDefault()
                                                setEditing(false)
                                            }
                                        }}
                                    />
                                    <div className="HogsActions">
                                        <Button type="button" onClick={() => setEditing(false)}>
                                            Cancel
                                        </Button>
                                        <Button
                                            type="submit"
                                            variant="primary"
                                            disabled={busy || !mission.trim() || mission.trim() === topic.mission}
                                        >
                                            Save
                                        </Button>
                                    </div>
                                </form>
                            ) : (
                                <p className="HogsMission whitespace-pre-wrap">{topic.mission || 'No mission yet'}</p>
                            )}
                        </article>
                        <div className="HogsSection__title">
                            <h2>Goals</h2>
                            <Button
                                size="sm"
                                variant="outline"
                                nativeButton={false}
                                render={<LinkPrimitive to={askGoal} />}
                            >
                                New goal
                            </Button>
                        </div>
                        <div className="HogsCard">
                            {goals.length ? (
                                goals.map((g) => (
                                    <button
                                        className="HogsDetailRow HogsGoalRow"
                                        key={g.id}
                                        onClick={() => onItem(g.id)}
                                    >
                                        <span className="HogsRowGlyph">
                                            <IconTarget />
                                        </span>
                                        <span className="flex-1">
                                            <strong>{g.text}</strong>
                                            <small>{progressLabel(g)}</small>
                                        </span>
                                        {g.progress && (
                                            <span
                                                className="HogsGoalStatus"
                                                data-status={goalOnTrack(g) ? 'on' : 'off'}
                                            >
                                                {goalOnTrack(g) ? 'On track' : 'Off track'}
                                            </span>
                                        )}
                                        <IconChevronRight className="size-4" />
                                    </button>
                                ))
                            ) : (
                                <>
                                    <h3>No goals yet</h3>
                                    <p>Tell the agent in chat what success looks like.</p>
                                </>
                            )}
                        </div>
                    </>
                ))}
            {section === 'facts' && (
                <>
                    <div className={fact ? 'HogsFactDetail' : facts.length ? 'HogsCard' : 'HogsWorkZero'}>
                        {fact ? (
                            <>
                                <h2>{fact.text}</h2>
                                <p className="HogsFactDetail__credit">{factCredit(fact)}</p>
                                <div className="HogsActions">
                                    <Button
                                        size="sm"
                                        disabled={busy}
                                        onClick={async () => {
                                            if (await run({ kind: 'RemoveFact', fact: fact.id })) {
                                                onItem(null)
                                            }
                                        }}
                                    >
                                        Remove fact
                                    </Button>
                                </div>
                                {sourceThread && (
                                    <div className="HogsFactEvidence">
                                        <h3>Source</h3>
                                        <strong>{sourceThread.subject || sourceThread.summary}</strong>
                                        {evidence && <blockquote>{evidence.text}</blockquote>}
                                        {sourceThread.report_sources ? (
                                            <Link to={hogUrl(hog, 'inbox', sourceThread.id)}>Open source report</Link>
                                        ) : sourceThread.messages[0]?.id === sourceThread.id &&
                                          sourceThread.messages[0]?.producer === 'User' ? (
                                            <Link to={hogUrl(hog, 'chat', sourceThread.id)}>Open original request</Link>
                                        ) : null}
                                    </div>
                                )}
                            </>
                        ) : facts.length ? (
                            facts.map((f) => (
                                <div className="HogsRecord" key={f.id}>
                                    <button className="HogsDetailRow" onClick={() => onItem(f.id)}>
                                        <span className="HogsRowGlyph">
                                            <IconLightBulb />
                                        </span>
                                        <strong>{f.text}</strong>
                                        <small>{factCredit(f)}</small>
                                    </button>
                                    <Button
                                        className="HogsKnowledge__remove"
                                        size="icon-sm"
                                        variant="link-muted"
                                        aria-label="Remove fact"
                                        title="Remove fact"
                                        disabled={busy}
                                        onClick={() => void run({ kind: 'RemoveFact', fact: f.id })}
                                    >
                                        <IconTrash />
                                    </Button>
                                </div>
                            ))
                        ) : (
                            <>
                                <HogFloat size={112} />
                                <h3>No facts yet</h3>
                                <p>The agent adds facts when it reads the inbox. Each fact links to its source.</p>
                            </>
                        )}
                    </div>
                </>
            )}
            {section === 'rules' && (
                <>
                    <header>
                        <h2>Checks</h2>
                        <p>What the agent checks before it changes anything.</p>
                    </header>
                    <div className="HogsCard HogsRecord">
                        <span>
                            <strong>Check facts</strong>
                            <small>Show changes that do not agree with the facts.</small>
                        </span>
                        <Switch
                            size="sm"
                            aria-label="Check facts"
                            checked={topic.settings?.check_facts ?? true}
                            disabled={busy}
                            onCheckedChange={(enabled) =>
                                void run({ kind: 'SetTopicSetting', key: 'check_facts', enabled })
                            }
                        />
                    </div>
                    <header>
                        <h2>Inbox</h2>
                        <p>What reaches this Hog’s inbox.</p>
                    </header>
                    <div className="HogsCard HogsRecord">
                        <span>
                            <strong>PostHog Scout reports</strong>
                            <small>
                                {topic.settings?.scout_feed == null
                                    ? 'Send PostHog Scout reports to this inbox.'
                                    : topic.settings.scout_feed === ''
                                      ? 'All Scout reports for this project go to this inbox.'
                                      : `Scout reports about “${topic.settings.scout_feed}” go to this inbox.`}
                            </small>
                        </span>
                        <Switch
                            size="sm"
                            aria-label="PostHog Scout reports"
                            checked={topic.settings?.scout_feed != null}
                            disabled={busy}
                            onCheckedChange={(enabled) => void run({ kind: 'SetScoutFeed', feed: enabled ? '' : null })}
                        />
                    </div>
                    <header>
                        <h2>Rules</h2>
                        <p>The agent follows these before it acts.</p>
                    </header>
                    <div className="HogsCard">
                        {rules.length ? (
                            (rule ? [rule] : rules).map((r) => (
                                <div key={r.id} className="HogsRecord">
                                    <span>
                                        <span className="HogsRowGlyph">
                                            <IconShield />
                                        </span>
                                        <strong>{r.text}</strong>
                                        <small>
                                            {r.from_task ? 'From an approval' : 'Added'} ·{' '}
                                            {dayjs(r.created_at).fromNow()}
                                        </small>
                                    </span>
                                    <Button
                                        className="HogsKnowledge__remove"
                                        size="icon-sm"
                                        variant="link-muted"
                                        aria-label="Remove rule"
                                        title="Remove rule"
                                        disabled={busy}
                                        onClick={() => void run({ kind: 'RemoveRule', rule: r.id })}
                                    >
                                        <IconTrash />
                                    </Button>
                                </div>
                            ))
                        ) : (
                            <>
                                <h3>No rules yet</h3>
                                <p>When you approve an action, you can make it a rule.</p>
                            </>
                        )}
                    </div>
                </>
            )}
            {section !== 'mission' && removed.length > 0 && (
                <details className="HogsCard">
                    <summary>Recently removed</summary>
                    {removed.map((entry) => (
                        <div className="HogsRecord" key={entry.id}>
                            <span>{entry.text}</span>
                            <Button
                                disabled={busy}
                                onClick={() =>
                                    void run(
                                        section === 'facts'
                                            ? { kind: 'RestoreFact', fact: entry.id }
                                            : { kind: 'RestoreRule', rule: entry.id }
                                    )
                                }
                            >
                                Restore
                            </Button>
                        </div>
                    ))}
                </details>
            )}
        </div>
    )
}
