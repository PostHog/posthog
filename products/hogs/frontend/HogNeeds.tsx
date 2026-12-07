import './hogsWorkspace.scss'
import './hogWork.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { IconFlag } from '@posthog/icons'

import { Link } from 'lib/lemon-ui/Link'

import { HogFloat } from './HogFloat'
import { hogLogic } from './hogLogic'
import { HogNeedsRow } from './HogNeedsRow'
import { HogNotFound } from './HogNotFound'
import { type HogSectionProps, hogUrl } from './hogSections'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { HogTaskDetail } from './HogTaskDetail'
import { HogThreadDetail } from './HogThreadDetail'
import { groupedReviews, needContext, needTitle, reviewThreads, selectedReviewThread } from './hogWorkState'

function ChatRedirect({ to }: { to: string }): null {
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
    const threads = reviewThreads(state)
    const task =
        props.item &&
        groupedReviews(state)
            .flatMap((group) => group.tasks)
            .find((task) => task.id === props.item)
    const thread = selectedReviewThread(state, props.item)
    if (task) {
        return task.assignment === 'ChatAnswer' ? (
            <Link to={hogUrl(props.hog)}>Reply in chat</Link>
        ) : (
            <HogTaskDetail key={task.id} {...props} task={task} />
        )
    }
    if (thread?.need) {
        return <ChatRedirect to={hogUrl(props.hog, 'chat', `${thread.id}-reply-0`)} />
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
    const caughtUp = !threads.length
    return (
        <section>
            {caughtUp && (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>All caught up</h3>
                    <p>Nothing needs you right now.</p>
                </div>
            )}
            {threads.map((thread) => (
                <HogNeedsRow
                    key={thread.id}
                    icon={<IconFlag />}
                    title={thread.need ? needTitle(state, thread.need, thread.subject) : thread.subject}
                    detail={
                        state.goal_findings?.[thread.id]?.finding ||
                        (thread.need ? needContext(state, thread.need) : undefined)
                    }
                    time={thread.need?.opened_at || thread.created_at}
                    onOpen={() => router.actions.push(hogUrl(props.hog, 'chat', `${thread.id}-reply-0`))}
                />
            ))}
        </section>
    )
}
