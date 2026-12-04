import { Link } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'

import {
    LatestClusterRunStatusApi,
    type ClusterRunSummaryApi,
    type LatestClusterRunApi,
} from '../../../generated/api.schemas'
import { SetupState } from '../../shared/components/SetupState'
import { HomeSection } from './HomeSection'
import { HomeSectionMessage } from './HomeSectionMessage'
import { HomeSectionRetry } from './HomeSectionRetry'
import { HomeSectionSkeleton } from './HomeSectionSkeleton'

export interface TopTopicsSectionProps {
    /** Null while the run loads, or after a failed read. */
    latest: LatestClusterRunApi | null
    loading: boolean
    failure: 'error' | 'forbidden' | null
    onRetry: () => void
    clusterHref: (clusterId: number) => string
    viewAllHref: string
    setupHref: string
    docsUrl: string
}

const SKELETON_ROWS = 4

const EXAMPLE_TOPICS = [
    { id: 1, title: 'Backing up photos before hibernation', share: 0.31 },
    { id: 2, title: 'Sharing foraging maps with family', share: 0.22 },
    { id: 3, title: 'Restoring a deleted burrow plan', share: 0.14 },
    { id: 4, title: 'Upgrading to a bigger plan', share: 0.09 },
    { id: 5, title: 'Storage for night-time videos', share: 0.06 },
]

function runLabel(run: ClusterRunSummaryApi): string {
    const days = run.windowDays
    return `Latest run of ${run.jobName} · ${dayjs(run.ranAt).format('MMM D, YYYY')} · last ${days} ${days === 1 ? 'day' : 'days'}`
}

function percentage(share: number): string {
    const percent = share * 100
    return `${percent > 0 && percent < 1 ? '<1' : Math.round(percent)}%`
}

function TopicRow({
    title,
    share,
    topShare,
    href,
}: {
    title: string
    share: number
    topShare: number
    /** Null for an example row, which links nowhere and carries no data-attr. */
    href: string | null
}): JSX.Element {
    const width = topShare > 0 ? (share / topShare) * 100 : 0
    const content = (
        <>
            <div className="flex min-w-0 items-center justify-between gap-2">
                <span className="min-w-0 truncate" title={title}>
                    {title}
                </span>
                <span className="whitespace-nowrap text-sm tabular-nums">{percentage(share)}</span>
            </div>
            <div className="h-1 rounded bg-surface-secondary">
                {width > 0 ? (
                    <div
                        className="h-1 rounded bg-accent"
                        style={{ width: `${width}%` }}
                        data-attr={href === null ? undefined : 'home-topic-row-bar'}
                    />
                ) : null}
            </div>
        </>
    )
    if (href === null) {
        return <div className="flex min-w-0 flex-col gap-1 p-1">{content}</div>
    }
    return (
        <Link
            to={href}
            subtle
            className="flex min-w-0 flex-col gap-1 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-topic-row"
        >
            {content}
        </Link>
    )
}

function ExampleTopics(): JSX.Element {
    const topShare = Math.max(...EXAMPLE_TOPICS.map((topic) => topic.share))
    return (
        <div className="flex flex-col gap-1">
            {EXAMPLE_TOPICS.map((topic) => (
                <TopicRow key={topic.id} title={topic.title} share={topic.share} topShare={topShare} href={null} />
            ))}
        </div>
    )
}

function Body({
    latest,
    loading,
    failure,
    onRetry,
    clusterHref,
    setupHref,
    docsUrl,
}: TopTopicsSectionProps): JSX.Element {
    if (failure === 'forbidden') {
        return <HomeSectionMessage text="You don't have access to topics" />
    }
    if (failure === 'error') {
        return (
            <HomeSectionRetry
                text="Could not load the topics"
                onRetry={onRetry}
                // pinned: data-attrs feed autocapture; tests find the retry by this value
                data-attr="home-topics-retry"
            />
        )
    }
    if (loading || latest === null) {
        return <HomeSectionSkeleton rows={SKELETON_ROWS} rowHeight="h-8" />
    }
    if (latest.status === LatestClusterRunStatusApi.NotSetUp) {
        return (
            <SetupState
                title="See what people ask your AI about"
                description="Clusters group your traces by topic once a day. Set them up and your top topics show here."
                primaryAction={{
                    label: 'Set up clusters',
                    to: setupHref,
                    // pinned: data-attrs feed autocapture; dashboards find the link by this value
                    'data-attr': 'home-topics-set-up',
                }}
                secondaryAction={{
                    label: 'Learn more',
                    to: docsUrl,
                    targetBlank: true,
                    'data-attr': 'home-topics-learn-more',
                }}
                example={<ExampleTopics />}
            />
        )
    }
    if (latest.status === LatestClusterRunStatusApi.NoRun || !latest.run) {
        return (
            <SetupState
                title="No topics yet"
                description="Clusters run once a day and need enough recent traces to find topics. Your topics show here once a run finds them."
                secondaryAction={{ label: 'Go to clusters', to: setupHref, 'data-attr': 'home-topics-go-to-clusters' }}
                example={<ExampleTopics />}
            />
        )
    }
    const { clusters } = latest.run
    if (clusters.length === 0) {
        return <HomeSectionMessage text="No topics in this run" />
    }
    const topShare = Math.max(0, ...clusters.map((cluster) => cluster.share))
    return (
        <div className="flex flex-col gap-1">
            {clusters.map((cluster) => (
                <TopicRow
                    key={cluster.id}
                    title={cluster.title}
                    share={cluster.share}
                    topShare={topShare}
                    href={clusterHref(cluster.id)}
                />
            ))}
        </div>
    )
}

export function TopTopicsSection(props: TopTopicsSectionProps): JSX.Element {
    const run = !props.loading && !props.failure ? props.latest?.run : null
    return (
        <HomeSection
            title="Top topics"
            headerContent={
                run ? (
                    <span className="min-w-0 truncate text-xs text-secondary" title={runLabel(run)}>
                        {runLabel(run)}
                    </span>
                ) : null
            }
            viewAllHref={props.viewAllHref}
            // pinned: data-attrs feed autocapture; dashboards and tests find the link and the section by these values
            viewAllDataAttr="home-topics-view-all"
            data-attr="home-section-topics"
        >
            <Body {...props} />
        </HomeSection>
    )
}
