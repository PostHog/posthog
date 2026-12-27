import { cleanup, fireEvent, render } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { makeEvalResult } from '../homeFixtures'
import { EvalsToInspectSection, type EvalsToInspectSectionProps } from './EvalsToInspectSection'

const EVALUATIONS = [
    makeEvalResult({ id: 'eval-tone', name: 'Tone stays polite', gradedCount: 2400 }),
    makeEvalResult({ id: 'eval-sql', name: 'Generated SQL runs', gradedCount: 0, attentionReasons: ['silent'] }),
]

function renderSection(props: Partial<EvalsToInspectSectionProps> = {}): ReturnType<typeof render> {
    return render(
        <EvalsToInspectSection
            evaluations={EVALUATIONS}
            buckets={['2026-11-12', '2026-11-13']}
            loading={false}
            state="ok"
            onRetry={jest.fn()}
            viewAllHref="/ai-evals/evaluations?date_from=2026-11-12"
            createHref="/ai-evals/evaluations/templates"
            docsUrl="https://posthog.com/docs/ai-evals/evaluations"
            rowHref={(id) => `/ai-evals/evaluations/${id}?date_from=2026-11-12`}
            renderChange={(row) => <span>{row.id} change</span>}
            renderTrend={(row, buckets) => <span>{`${row.id} over ${buckets.length} buckets`}</span>}
            formatHeadline={(row) => `${row.id} headline`}
            attentionLabels={{ errored: 'Errored', silent: 'No recent results', worse: 'Worse than before' }}
            maxDays={90}
            {...props}
        />
    )
}

function rows(container: HTMLElement): HTMLElement[] {
    return Array.from(container.querySelectorAll<HTMLElement>('[data-attr="home-eval-row"]'))
}

function href(element: Element | null): string | undefined {
    return element?.getAttribute('href')?.replace('/project/997', '')
}

describe('EvalsToInspectSection', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(cleanup)

    it('rows show name, why they are listed, headline, change, trend and graded count, and link to their evaluation', () => {
        const { container } = renderSection()

        const [tone, sql] = rows(container)
        expect(tone.textContent).toBe(
            'Tone stays politeeval-tone change2,400 gradedeval-tone over 2 bucketseval-tone headline'
        )
        expect(sql.textContent).toBe(
            'Generated SQL runsNo recent resultseval-sql change0 gradedeval-sql over 2 bucketseval-sql headline'
        )
        expect(rows(container).map(href)).toEqual([
            '/ai-evals/evaluations/eval-tone?date_from=2026-11-12',
            '/ai-evals/evaluations/eval-sql?date_from=2026-11-12',
        ])
        expect(
            href(container.querySelector('[data-attr="home-section-evals"] [data-attr="home-evals-view-all"]'))
        ).toBe('/ai-evals/evaluations?date_from=2026-11-12')
    })

    test.each([
        { state: 'no_evals', copy: "Track the quality of your AI's answers" },
        { state: 'no_results', copy: 'No eval results in this range' },
        { state: 'range_too_long', copy: 'Evals compare at most 90 days' },
        { state: 'failed', copy: 'Could not load the evals' },
        { state: 'forbidden', copy: "You don't have access to evals" },
    ] as const)('$state shows "$copy" and no rows', ({ state, copy }) => {
        const { container, queryByText } = renderSection({ state })

        expect(queryByText(copy)).not.toBeNull()
        expect(rows(container)).toHaveLength(0)
    })

    it('loading shows a skeleton and no rows of the previous range', () => {
        const { container } = renderSection({ loading: true })

        expect(container.querySelector('.LemonSkeleton')).not.toBeNull()
        expect(rows(container)).toHaveLength(0)
    })

    it('no evals offers Create eval and the docs', () => {
        const { container } = renderSection({ state: 'no_evals', evaluations: [] })

        const create = container.querySelector('[data-attr="home-evals-create"]')
        expect(create?.textContent).toBe('Create eval')
        expect(href(create)).toBe('/ai-evals/evaluations/templates')
        const learnMore = container.querySelector('[data-attr="home-evals-learn-more"]')
        expect(learnMore?.getAttribute('href')).toBe('https://posthog.com/docs/ai-evals/evaluations')
        expect(learnMore?.getAttribute('target')).toBe('_blank')
    })

    it('failure calls onRetry', () => {
        const onRetry = jest.fn()
        const { container } = renderSection({ state: 'failed', evaluations: null, onRetry })

        fireEvent.click(container.querySelector('[data-attr="home-evals-retry"]')!)
        expect(onRetry).toHaveBeenCalledTimes(1)
    })
})
