import './hogsWorkspace.scss'
import './hogWork.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { IconFlag, IconListCheck, IconMessage, IconPause, IconStopFilled, IconWarning } from '@posthog/icons'

import { Link } from 'lib/lemon-ui/Link'

import { HogFloat } from './HogFloat'
import { hogLogic } from './hogLogic'
import { HogNeedsRow } from './HogNeedsRow'
import { HogNotFound } from './HogNotFound'
import { type HogSectionProps, hogUrl } from './hogSections'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { proposalSummary, setupMessageId, setupProposal } from './hogSetup'
import { HogTaskDetail } from './HogTaskDetail'
import { HogThreadDetail } from './HogThreadDetail'
import { groupedReviews, reviewThreads, selectedReviewThread } from './hogWorkState'

function SetupRedirect({ to }: { to: string }): null {
    useEffect(() => {
        router.actions.replace(to)
    }, [to])
    return null
}

export function HogNeeds(props: HogSectionProps): JSX.Element {
    const { state } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    if (!state) {
        return <HogSectionSkeleton shape="needs" label="Loading reviews" />
    }
    const reviews = groupedReviews(state)
    const threads = reviewThreads(state)
    const task = reviews.flatMap((group) => group.tasks).find((task) => task.id === props.item)
    const thread = selectedReviewThread(state, props.item)
    if (task) {
        return task.assignment === 'ChatAnswer' ? (
            <Link to={hogUrl(props.hog)}>Reply in chat</Link>
        ) : (
            <HogTaskDetail key={task.id} {...props} task={task} />
        )
    }
    if (thread && setupProposal(thread)) {
        return <SetupRedirect to={hogUrl(props.hog, 'chat', setupMessageId(thread))} />
    }
    if (thread) {
        return <HogThreadDetail key={thread.id} {...props} thread={thread} />
    }
    if (props.item) {
        return (
            <HogNotFound
                title="Not found"
                description="It may have been handled already, or the link is out of date."
                action="Back to Needs you"
                onAction={() => props.onItem(null)}
            />
        )
    }
    const caughtUp = !reviews.length && !threads.length
    return (
        <section>
            {caughtUp && (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>All caught up</h3>
                    <p>Nothing needs you right now.</p>
                </div>
            )}
            {reviews.map(({ kind, title, tasks: attempts }, i, groups) => {
                const latest = attempts[0]
                return (
                    <div key={latest.id}>
                        {groups[i - 1]?.kind !== kind && (
                            <h4 className="HogsWorkReviewTitle">
                                {kind} <small>{groups.filter((g) => g.kind === kind).length}</small>
                            </h4>
                        )}
                        <HogNeedsRow
                            icon={
                                kind === 'Questions' ? (
                                    <IconMessage />
                                ) : kind === 'Failed runs' ? (
                                    <IconWarning />
                                ) : kind === 'Stopped runs' ? (
                                    <IconStopFilled />
                                ) : kind === 'Waiting for budget' ? (
                                    <IconPause />
                                ) : (
                                    <IconFlag />
                                )
                            }
                            tone={kind === 'Failed runs' ? 'danger' : undefined}
                            title={title}
                            detail={latest.input_question || latest.result || latest.draft || latest.instructions}
                            meta={attempts.length > 1 ? `${attempts.length} attempts` : undefined}
                            time={latest.updated_at}
                            onOpen={() =>
                                latest.assignment === 'ChatAnswer'
                                    ? router.actions.push(hogUrl(props.hog))
                                    : props.onItem(latest.id)
                            }
                        />
                    </div>
                )
            })}
            {threads.length > 0 && (
                <h4 className="HogsWorkReviewTitle">
                    Decisions <small>{threads.length}</small>
                </h4>
            )}
            {threads.map((t) => {
                const setup = setupProposal(t)
                return setup ? (
                    <HogNeedsRow
                        key={t.id}
                        icon={<IconListCheck />}
                        title="Review the proposed setup"
                        detail={proposalSummary(setup)}
                        time={t.updated_at}
                        onOpen={() => router.actions.push(hogUrl(props.hog, 'chat', setupMessageId(t)))}
                    />
                ) : (
                    <HogNeedsRow
                        key={t.id}
                        icon={<IconFlag />}
                        title={t.subject || t.summary}
                        detail={typeof t.state === 'object' ? t.state.NeedsYou?.reason : undefined}
                        time={t.updated_at}
                        onOpen={() => props.onItem(t.id)}
                    />
                )
            })}
        </section>
    )
}
