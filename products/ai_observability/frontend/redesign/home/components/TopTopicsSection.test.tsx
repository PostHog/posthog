import { cleanup, fireEvent, render } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import {
    CLUSTER_RUN,
    LATEST_CLUSTER_RUN,
    LATEST_CLUSTER_RUN_NO_TOPICS,
    LATEST_CLUSTER_RUN_NONE,
    LATEST_CLUSTER_RUN_NOT_SET_UP,
} from '../homeFixtures'
import { TopTopicsSection, type TopTopicsSectionProps } from './TopTopicsSection'

function renderSection(props: Partial<TopTopicsSectionProps> = {}): ReturnType<typeof render> {
    return render(
        <TopTopicsSection
            latest={LATEST_CLUSTER_RUN}
            loading={false}
            failure={null}
            onRetry={jest.fn()}
            clusterHref={(id) => `/ai-observability/clusters/run-1/${id}`}
            viewAllHref="/ai-observability/clusters/run-1"
            setupHref="/ai-observability/clusters"
            docsUrl="https://posthog.com/docs/ai-observability/clusters"
            {...props}
        />
    )
}

describe('TopTopicsSection', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(cleanup)

    it('ok shows title, share bar and percentage per cluster', () => {
        const { container } = renderSection()

        const rows = Array.from(container.querySelectorAll('[data-attr="home-topic-row"]'))
        expect(rows).toHaveLength(4)
        expect(rows[0].textContent).toContain('Refund and billing questions')
        expect(rows[0].textContent).toContain('28%')
        expect(rows[0].getAttribute('href')).toContain('/ai-observability/clusters/run-1/3')
        expect(rows[0].querySelector<HTMLElement>('[data-attr="home-topic-row-bar"]')?.style.width).toBe('100%')
        expect(rows[1].querySelector<HTMLElement>('[data-attr="home-topic-row-bar"]')?.style.width).toMatch(/^67\.8/)
    })

    test.each([
        { windowDays: 7, label: 'Latest run of Default - traces · Nov 30, 2026 · last 7 days' },
        { windowDays: 1, label: 'Latest run of Default - traces · Nov 30, 2026 · last 1 day' },
    ])('labels the run "$label" from its job and window days', ({ windowDays, label }) => {
        const { container } = renderSection({
            latest: { ...LATEST_CLUSTER_RUN, run: { ...CLUSTER_RUN, windowDays } },
        })

        expect(container.querySelector('[data-attr="home-section-topics"]')?.textContent).toContain(label)
    })

    it('a run with no topics says so', () => {
        const { container } = renderSection({ latest: LATEST_CLUSTER_RUN_NO_TOPICS })

        expect(container.textContent).toContain('No topics in this run')
        expect(container.querySelectorAll('[data-attr="home-topic-row"]')).toHaveLength(0)
    })

    it('not_set_up pitches clusters over example rows that are not real rows', () => {
        const { container } = renderSection({ latest: LATEST_CLUSTER_RUN_NOT_SET_UP })

        expect(container.textContent).toContain('See what people ask your AI about')
        const setUp = container.querySelector('[data-attr="home-topics-set-up"]')
        expect(setUp?.textContent).toBe('Set up clusters')
        expect(setUp?.getAttribute('href')).toMatch(/\/ai-observability\/clusters$/)
        expect(container.querySelector('[data-attr="home-topics-learn-more"]')?.getAttribute('href')).toBe(
            'https://posthog.com/docs/ai-observability/clusters'
        )
        expect(container.querySelectorAll('[data-attr="home-topic-row"]')).toHaveLength(0)
        expect(container.querySelectorAll('[data-attr="home-topic-row-bar"]')).toHaveLength(0)
    })

    it('no_run says what clusters need and links to them, with no setup button', () => {
        const { container } = renderSection({ latest: LATEST_CLUSTER_RUN_NONE })

        expect(container.textContent).toContain('No topics yet')
        expect(container.textContent).toContain('Clusters run once a day and need enough recent traces to find topics.')
        expect(container.querySelector('[data-attr="home-topics-go-to-clusters"]')?.getAttribute('href')).toMatch(
            /\/ai-observability\/clusters$/
        )
        expect(container.querySelector('[data-attr="home-topics-set-up"]')).toBeNull()
        expect(container.querySelectorAll('[data-attr="home-topic-row"]')).toHaveLength(0)
    })

    it('forbidden shows a plain message', () => {
        const { container } = renderSection({ latest: null, failure: 'forbidden' })

        expect(container.textContent).toContain("You don't have access to topics")
        expect(container.querySelector('[data-attr="home-topics-retry"]')).toBeNull()
    })

    it('failure shows Retry', () => {
        const onRetry = jest.fn()
        const { container } = renderSection({ latest: null, failure: 'error', onRetry })

        fireEvent.click(container.querySelector('[data-attr="home-topics-retry"]')!)

        expect(onRetry).toHaveBeenCalledTimes(1)
    })

    it('loading shows no rows or messages', () => {
        const { container } = renderSection({ latest: null, loading: true })

        expect(container.querySelectorAll('[data-attr="home-topic-row"]')).toHaveLength(0)
        expect(container.textContent).not.toContain('Not set up')
    })
})
