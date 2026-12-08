import type { Meta, StoryObj } from '@storybook/react'

import { LemonBanner } from '@posthog/lemon-ui'

import { makeLoadedTraceCells } from '../../traces/testFixtures'
import { EVALS_PAGE_PIECES } from '../EvalsToInspectHost'
import {
    EVALS_OVERVIEW,
    LATEST_CLUSTER_RUN,
    METRICS,
    METRICS_NOT_SET_UP,
    RANGE_TOO_LONG_DETAIL,
    TILE_LINKS,
    TO_REVIEW_PAGE,
} from '../homeFixtures'
import { EvalsToInspectSection } from './EvalsToInspectSection'
import { ExpensivePeopleSection } from './ExpensivePeopleSection'
import { HomeLayout } from './HomeLayout'
import { HomeRangeTooLong } from './HomeRangeTooLong'
import { KpiTileRow } from './KpiTileRow'
import { OpenDashboardLink } from './OpenDashboardLink'
import { TopTopicsSection } from './TopTopicsSection'
import { ToReviewSection } from './ToReviewSection'

const TO_REVIEW_CELLS = makeLoadedTraceCells(TO_REVIEW_PAGE.items.map((item) => item.id))

const meta: Meta<typeof HomeLayout> = {
    title: 'Scenes-App/AI observability/Home/Home layout',
    component: HomeLayout,
    parameters: { testOptions: { snapshotBrowsers: [] } },
    args: {
        filters: <span>Last 7 days</span>,
        dashboardLink: <OpenDashboardLink dashboardId={42} />,
        tiles: (
            <KpiTileRow
                metrics={METRICS}
                loading={false}
                links={TILE_LINKS}
                openChartKey={null}
                onToggleChart={() => {}}
            />
        ),
        showComparison: true,
        instrumentation: <LemonBanner type="info">Instrumentation slot</LemonBanner>,
        topics: (
            <TopTopicsSection
                latest={LATEST_CLUSTER_RUN}
                loading={false}
                failure={null}
                onRetry={() => {}}
                clusterHref={(id) => `/ai-observability/clusters/run-2026-11-30/${id}`}
                viewAllHref="/ai-observability/clusters/run-2026-11-30"
                setupHref="/ai-observability/clusters"
                docsUrl="https://posthog.com/docs/ai-observability/clusters"
            />
        ),
        expensivePeople: (
            <ExpensivePeopleSection
                people={null}
                loading
                failed={false}
                needsIdentification={false}
                docsUrl=""
                onRetry={() => {}}
                personHref={() => ''}
                viewAllHref=""
            />
        ),
        toReview: (
            <ToReviewSection
                items={TO_REVIEW_PAGE.items}
                loading={false}
                failure={null}
                previews={TO_REVIEW_CELLS.previews}
                people={TO_REVIEW_CELLS.people}
                onRetry={() => {}}
                traceHref={(item) => `/ai-observability/traces?view=needs_review&trace=${item.id}`}
                viewAllHref="/ai-observability/traces?view=needs_review"
            />
        ),
        evals: (
            <EvalsToInspectSection
                evaluations={EVALS_OVERVIEW.evaluations.slice(0, 5)}
                buckets={EVALS_OVERVIEW.buckets}
                loading={false}
                state="ok"
                onRetry={() => {}}
                viewAllHref="/ai-evals/evaluations"
                createHref="/ai-evals/evaluations/templates"
                docsUrl="https://posthog.com/docs/ai-evals/evaluations"
                rowHref={(id) => `/ai-evals/evaluations/${id}`}
                {...EVALS_PAGE_PIECES}
            />
        ),
    },
}
export default meta

type Story = StoryObj<typeof HomeLayout>

export const Wide: Story = {}

export const NarrowContainer: Story = {
    decorators: [
        (StoryComponent) => (
            <div className="w-130">
                <StoryComponent />
            </div>
        ),
    ],
}

export const AllNotSetUp: Story = {
    args: {
        tiles: (
            <KpiTileRow
                metrics={METRICS_NOT_SET_UP}
                loading={false}
                links={TILE_LINKS}
                openChartKey={null}
                onToggleChart={() => {}}
            />
        ),
    },
}

export const Loading: Story = {
    args: {
        tiles: <KpiTileRow metrics={null} loading links={TILE_LINKS} openChartKey={null} onToggleChart={() => {}} />,
        showComparison: false,
    },
}

export const RangeTooLong: Story = {
    args: { tiles: <HomeRangeTooLong detail={RANGE_TOO_LONG_DETAIL} />, showComparison: false },
}
