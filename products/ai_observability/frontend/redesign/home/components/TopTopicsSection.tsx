import { LemonButton, Link } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'

import {
    LatestClusterRunStatusApi,
    type ClusterRunSummaryApi,
    type LatestClusterRunApi,
} from '../../../generated/api.schemas'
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
}

const SKELETON_ROWS = 4

function runLabel(run: ClusterRunSummaryApi): string {
    const days = run.windowDays
    return `Latest run · ${dayjs(run.ranAt).format('MMM D, YYYY')} · last ${days} ${days === 1 ? 'day' : 'days'}`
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
    href: string
}): JSX.Element {
    const width = topShare > 0 ? (share / topShare) * 100 : 0
    return (
        <Link
            to={href}
            subtle
            className="flex min-w-0 flex-col gap-1 rounded p-1 hover:bg-surface-secondary"
            // pinned: data-attrs feed autocapture; dashboards and tests find the row by this value
            data-attr="home-topic-row"
        >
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
                        data-attr="home-topic-row-bar"
                    />
                ) : null}
            </div>
        </Link>
    )
}

function Body({ latest, loading, failure, onRetry, clusterHref, setupHref }: TopTopicsSectionProps): JSX.Element {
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
            <HomeSectionMessage text="Not set up">
                <LemonButton
                    size="xsmall"
                    type="primary"
                    to={setupHref}
                    // pinned: data-attrs feed autocapture; dashboards find the link by this value
                    data-attr="home-topics-set-up"
                >
                    Set up clusters
                </LemonButton>
            </HomeSectionMessage>
        )
    }
    if (latest.status === LatestClusterRunStatusApi.NoRun || !latest.run) {
        return <HomeSectionMessage text="No cluster run yet" />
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
