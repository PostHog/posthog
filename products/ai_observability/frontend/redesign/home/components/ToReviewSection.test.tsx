import { cleanup, fireEvent, render } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import {
    makeLoadedTraceCells,
    makeTraceListItem,
    makeTracePersonItem,
    makeTracePreview,
    ready,
} from '../../traces/testFixtures'
import { ToReviewSection, type ToReviewSectionProps } from './ToReviewSection'

const ITEMS = [
    makeTraceListItem({
        id: 't1',
        name: 'answer-billing-question',
        hasError: true,
        totals: { ...makeTraceListItem().totals, latencyMs: 12400, costUsd: 0.0021 },
    }),
    makeTraceListItem({ id: 't2', name: 'plan-trip', isSlow: true }),
    makeTraceListItem({ id: 't3', name: 'summarize-ticket', hasError: true, isSlow: true }),
]
const CELLS = makeLoadedTraceCells(ITEMS.map((item) => item.id))

function renderSection(props: Partial<ToReviewSectionProps> = {}): ReturnType<typeof render> {
    return render(
        <ToReviewSection
            items={ITEMS}
            loading={false}
            failure={null}
            previews={CELLS.previews}
            people={CELLS.people}
            onRetry={jest.fn()}
            traceHref={(item) => `/traces?trace=${item.id}`}
            viewAllHref="/traces?view=needs_review"
            {...props}
        />
    )
}

function rows(container: HTMLElement): HTMLElement[] {
    return Array.from(container.querySelectorAll<HTMLElement>('[data-attr="home-to-review-trace"]'))
}

describe('ToReviewSection', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(cleanup)

    it('shows error and slow tags from the row', () => {
        const { container } = renderSection()

        const tags = rows(container).map((row) =>
            Array.from(row.querySelectorAll('.LemonTag')).map((tag) => tag.textContent)
        )
        expect(tags).toEqual([['Error'], ['Slow'], ['Error', 'Slow']])
    })

    it('shows the input preview as the quote, and "No input" when the preview has none', () => {
        const previews = new Map(CELLS.previews)
        previews.set('t2', ready(makeTracePreview('t2', { input: null })))
        const { container } = renderSection({ previews })

        const [withInput, withoutInput] = rows(container)
        expect(withInput.textContent).toContain('Why was I charged twice this month?')
        expect(withoutInput.textContent).toContain('No input')
    })

    it('shows latency · cost and time · person', () => {
        const { container } = renderSection()

        const [row] = rows(container)
        expect(row.textContent).toContain('12.4s · $0.0021')
        expect(row.textContent).toMatch(new RegExp(`Sep 1, \\d\\d:15·.*${makeTracePersonItem('t1').person?.label}`))
    })

    it('empty shows "Nothing to review in this range"', () => {
        const { container, queryByText } = renderSection({ items: [] })

        expect(rows(container)).toHaveLength(0)
        expect(queryByText('Nothing to review in this range')).not.toBeNull()
    })

    it('failure shows Retry and calls onRetry', () => {
        const onRetry = jest.fn()
        const { container, queryByText } = renderSection({ items: null, failure: 'error', onRetry })

        expect(queryByText('Nothing to review in this range')).toBeNull()
        fireEvent.click(container.querySelector('[data-attr="home-to-review-retry"]')!)
        expect(onRetry).toHaveBeenCalledTimes(1)
    })

    it('no access says so, with no Retry', () => {
        const { container, queryByText } = renderSection({ items: null, failure: 'forbidden' })

        expect(queryByText("You don't have access to traces")).not.toBeNull()
        expect(container.querySelector('[data-attr="home-to-review-retry"]')).toBeNull()
    })

    it('a row links to traceHref', () => {
        const { container } = renderSection()

        expect(rows(container).map((row) => row.getAttribute('href')?.replace('/project/997', ''))).toEqual([
            '/traces?trace=t1',
            '/traces?trace=t2',
            '/traces?trace=t3',
        ])
        for (const row of rows(container)) {
            expect(row.querySelectorAll('a, button')).toHaveLength(0)
        }
        expect(container.querySelector('[data-attr="home-to-review-view-all"]')?.getAttribute('href')).toBe(
            '/project/997/traces?view=needs_review'
        )
    })
})
