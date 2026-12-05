import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useState } from 'react'
import { createPortal } from 'react-dom'

import { IconPlus, IconTrash } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { HogFloat } from './HogFloat'
import { HogRuleForm } from './HogRuleForm'
import { type RuleDecision, type RuleRow, actionName, ruleRows } from './hogRules'
import { HogContext, HogSectionProps } from './hogSections'
import { HogTime } from './HogTime'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

const decisionBadges: Record<RuleDecision, { label: string; variant: 'success' | 'default' | 'destructive' }> = {
    Allow: { label: 'Allowed', variant: 'success' },
    Ask: { label: 'Ask first', variant: 'default' },
    Deny: { label: 'Blocked', variant: 'destructive' },
}

function scopeTitle(kind: string): string {
    const name = actionName(kind)
    return name.charAt(0).toUpperCase() + name.slice(1)
}

function RuleLine({
    row,
    busy,
    onRemove,
    onOpen,
}: {
    row: RuleRow
    busy: boolean
    onRemove: () => void
    onOpen: (id: string) => void
}): JSX.Element {
    const { rule, permission, overriddenBy } = row
    const credit = (
        <>
            {rule.from_task ? 'From an approval' : 'Added'} <HogTime time={rule.created_at} />
        </>
    )
    return (
        <div className="HogsListRow" data-muted={overriddenBy || !permission ? '' : undefined}>
            <div className="HogsListRow__head">
                <div className="HogsListRow__main">
                    <span className="HogsKnowledgeRow__body">
                        <span className="HogsKnowledgeRow__text">
                            {permission ? scopeTitle(permission.kind) : rule.text}
                        </span>
                        {overriddenBy && (
                            <span className="HogsKnowledgeRow__meta">
                                Replaced by{' '}
                                <button
                                    type="button"
                                    className="HogsRuleLink"
                                    data-attr="hogs-rule-overridden-by"
                                    onClick={() => onOpen(overriddenBy.id)}
                                >
                                    {overriddenBy.text}
                                </button>
                            </span>
                        )}
                        <span className="HogsKnowledgeRow__meta">
                            {permission ? (
                                <>
                                    Written as “{rule.text}” · {credit}
                                </>
                            ) : (
                                credit
                            )}
                        </span>
                    </span>
                </div>
                {permission && (
                    <Badge
                        variant={overriddenBy ? 'default' : decisionBadges[permission.decision].variant}
                        data-decision={permission.decision}
                        data-overridden={overriddenBy ? '' : undefined}
                    >
                        {decisionBadges[permission.decision].label}
                        {overriddenBy && ' (replaced)'}
                    </Badge>
                )}
                <Button
                    size="icon-sm"
                    variant="link-muted"
                    aria-label="Remove rule"
                    tooltip="Remove rule"
                    data-attr="hogs-rule-remove"
                    disabled={busy}
                    onClick={onRemove}
                >
                    <IconTrash />
                </Button>
            </div>
        </div>
    )
}

export function HogRuleList({
    context,
    project,
    hog,
    item,
    onItem,
}: HogSectionProps & { context: HogContext }): JSX.Element {
    const { run, busy, error } = useHogCommand(project, hog)
    const header = useHogHeaderActions()
    const [adding, setAdding] = useState(false)
    const rows = ruleRows(context.topic.rules ?? [])
    const focused = rows.some((row) => row.rule.id === item)
    const shown = focused ? rows.filter((row) => row.rule.id === item) : rows
    const active = shown.filter((row) => row.permission && !row.overriddenBy).reverse()
    const replaced = shown.filter((row) => row.permission && row.overriddenBy).reverse()
    const other = shown.filter((row) => !row.permission)
    const removed = Object.values(context.removed_rules ?? {}).map(([, , rule]) => rule)
    const line = (row: RuleRow): JSX.Element => (
        <RuleLine
            key={row.rule.id}
            row={row}
            busy={busy}
            onOpen={onItem}
            onRemove={() => void run({ kind: 'RemoveRule', rule: row.rule.id })}
        />
    )
    return (
        <div className="HogsSection HogsKnowledge" data-section="rules">
            {header &&
                rows.length > 0 &&
                createPortal(
                    <Button size="sm" variant="outline" data-attr="hogs-rule-new" onClick={() => setAdding(true)}>
                        <IconPlus /> New rule
                    </Button>,
                    header
                )}
            {adding && (
                <HogRuleForm
                    busy={busy}
                    error={error}
                    onAdd={async (command) => Boolean(await run(command))}
                    onClose={() => setAdding(false)}
                />
            )}
            {error && !adding && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {rows.length ? (
                <>
                    <p className="HogsSectionIntro">
                        For actions that need approval. The newest rule for an action wins. Without one, the agent asks.
                    </p>
                    {active.length > 0 && <div className="HogsKnowledgeList">{active.map(line)}</div>}
                    {replaced.length > 0 && (
                        <details className="HogsKnowledgeMore" open={focused}>
                            <summary data-attr="hogs-rules-replaced-toggle">Replaced · {replaced.length}</summary>
                            <div className="HogsKnowledgeList">{replaced.map(line)}</div>
                        </details>
                    )}
                    {other.length > 0 && (
                        <details className="HogsKnowledgeMore" open={focused}>
                            <summary data-attr="hogs-rules-other-toggle">
                                Not used for approvals · {other.length}
                            </summary>
                            <div className="HogsKnowledgeList">{other.map(line)}</div>
                        </details>
                    )}
                </>
            ) : (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>No rules yet</h3>
                    <p>Rules say which actions the agent may take, must ask about, or must not take.</p>
                    <Button variant="outline" data-attr="hogs-rule-new" onClick={() => setAdding(true)}>
                        <IconPlus />
                        New rule
                    </Button>
                </div>
            )}
            {removed.length > 0 && (
                <details className="HogsKnowledgeMore">
                    <summary data-attr="hogs-rules-removed-toggle">Recently removed · {removed.length}</summary>
                    <div className="HogsKnowledgeList">
                        {removed.map((entry) => (
                            <div className="HogsKnowledgeRow" key={entry.id}>
                                <span className="HogsKnowledgeRow__body">
                                    <span className="HogsKnowledgeRow__text">{entry.text}</span>
                                </span>
                                <Button
                                    size="sm"
                                    variant="outline"
                                    data-attr="hogs-rule-restore"
                                    disabled={busy}
                                    onClick={() => void run({ kind: 'RestoreRule', rule: entry.id })}
                                >
                                    Restore
                                </Button>
                            </div>
                        ))}
                    </div>
                </details>
            )}
        </div>
    )
}
