import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconChevronRight, IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { HogTopicStateApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogFactConflict } from './HogFactConflict'
import { HogFactItem } from './HogFactItem'
import { type FactChoice, type FactReview, factReviews } from './hogFactReviews'
import { HogFloat } from './HogFloat'
import { HogNotFound } from './HogNotFound'
import { HogSectionProps, currentFacts, hogUrl } from './hogSections'
import { selectedReviewThread } from './hogWorkState'

export function HogFacts({
    context,
    project,
    hog,
    item,
    onItem,
}: HogSectionProps & { context: HogTopicStateApi }): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'facts' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const facts = currentFacts(context).sort((a, b) => b.provenance.at.localeCompare(a.provenance.at))
    const byId = new Map(context.topic.facts.map((f) => [f.id, f]))
    const reviews = factReviews(context)
    const reviewed = new Set(reviews.flatMap((review) => review.facts))
    const quiet = facts.filter((f) => !reviewed.has(f.id))
    const removed = Object.values(context.removed_facts)
    const missingItem = !!item && !reviewed.has(item) && !facts.some((f) => f.id === item)

    useEffect(() => {
        if (item) {
            document.getElementById(`hogs-fact-${item}`)?.scrollIntoView({ block: 'nearest' })
        }
    }, [item])

    if (missingItem) {
        return (
            <HogNotFound
                title="Fact not found"
                description="It may have been removed, or the link is out of date."
                action="Back to facts"
                onAction={() => onItem(null)}
            />
        )
    }

    const conflict = (review: FactReview): JSX.Element => {
        const thread = selectedReviewThread(context, review.thread)
        const answer = (choice: FactChoice): void => {
            if (thread) {
                void run({
                    kind: 'Answer',
                    thread: thread.id,
                    expected_review: thread.review_version,
                    suggestion: choice.suggestion,
                    task_id: crypto.randomUUID(),
                })
            }
        }
        return (
            <HogFactConflict
                key={review.key}
                review={review}
                facts={review.facts.flatMap((id) => byId.get(id) ?? [])}
                hog={hog}
                highlight={item}
                answerable={review.status === 'active' && !!thread}
                openable={!!thread}
                busy={busy}
                onAnswer={answer}
            />
        )
    }

    return (
        <div className="HogsSection HogsKnowledge" data-section="facts">
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {facts.length ? (
                <>
                    {reviews.map(conflict)}
                    {quiet.length > 0 && (
                        <section>
                            {reviews.length > 0 && <h3 className="HogsKnowledgeLabel">Other facts</h3>}
                            <div className="HogsKnowledgeList">
                                {quiet.map((f) => (
                                    <HogFactItem
                                        key={f.id}
                                        fact={f}
                                        context={context}
                                        hog={hog}
                                        open={f.id === item}
                                        busy={busy}
                                        onToggle={() => onItem(f.id === item ? null : f.id)}
                                        onRemove={async () => {
                                            if ((await run({ kind: 'RemoveFact', fact: f.id })) && f.id === item) {
                                                onItem(null)
                                            }
                                        }}
                                    />
                                ))}
                            </div>
                        </section>
                    )}
                </>
            ) : (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>No facts yet</h3>
                    <p>
                        The agent saves facts it learns from chat and the inbox. You can also tell it what to remember.
                    </p>
                    <Button
                        variant="outline"
                        data-attr="hogs-fact-empty-add"
                        nativeButton={false}
                        render={
                            <LinkPrimitive to={hogUrl(hog) + '?draft=' + encodeURIComponent('Remember this fact: ')} />
                        }
                    >
                        <IconPlus />
                        Add a fact
                    </Button>
                </div>
            )}
            {removed.length > 0 && (
                <details className="HogsKnowledgeMore">
                    <summary data-attr="hogs-facts-removed-toggle">
                        <IconChevronRight className="HogsGroupChevron" />
                        Recently removed <small>{removed.length}</small>
                    </summary>
                    <div className="HogsKnowledgeList">
                        {removed.map((entry) => (
                            <div className="HogsKnowledgeRow" key={entry.id}>
                                <span className="HogsKnowledgeRow__body">
                                    <span className="HogsKnowledgeRow__text">{entry.text}</span>
                                </span>
                                <Button
                                    size="sm"
                                    variant="outline"
                                    data-attr="hogs-fact-restore"
                                    disabled={busy}
                                    onClick={() => void run({ kind: 'RestoreFact', fact: entry.id })}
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
