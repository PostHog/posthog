import { brandTopicCellView, brandTopicMatrix, placeHeat, sortBrandTopicRows, visibilityHeat } from './brandTopicMatrix'
import { EXAMPLE_PROMPT_SET_RANKINGS } from './contentAutopilotStoryFixtures'

// pluralize joins the count and the noun with a non-breaking space.
const withSpaces = <T extends { tooltip: string }>(view: T): T => ({
    ...view,
    tooltip: view.tooltip.replace(/\u00a0/g, ' '),
})

const brand = (
    domain: string,
    isTarget: boolean,
    visibility: number
): (typeof EXAMPLE_PROMPT_SET_RANKINGS.brands)[0] => ({
    domain,
    brand_id: null,
    name: domain.split('.')[0],
    is_target: isTarget,
    answers_mentioning: 0,
    visibility,
    previous_visibility: null,
    sentiment_scored: 0,
    positive_share: null,
    neutral_share: null,
    negative_share: null,
    head_to_head: null,
})

const cell = (
    topic: string,
    domain: string,
    answers: number,
    mentioning: number,
    place: number | null
): (typeof EXAMPLE_PROMPT_SET_RANKINGS.topic_brands)[0] => ({
    topic,
    domain,
    answers,
    answers_mentioning: mentioning,
    visibility: mentioning / answers,
    answers_placed: mentioning,
    average_place: place,
})

describe('brandTopicMatrix', () => {
    it('puts your brand first, keeps the rankings order for the rest and fills cells the response leaves out', () => {
        const matrix = brandTopicMatrix({
            competitors_confirmed: true,
            brands: [brand('rival.io', false, 0.6), brand('example.com', true, 0.4), brand('acme.io', false, 0.2)],
            topic_brands: [cell('Pricing', 'rival.io', 10, 6, 1.5), cell('Pricing', 'example.com', 10, 4, 2)],
        })

        expect(matrix.brands).toEqual([
            { domain: 'example.com', label: 'example.com', isTarget: true },
            { domain: 'rival.io', label: 'rival', isTarget: false },
            { domain: 'acme.io', label: 'acme', isTarget: false },
        ])
        expect(matrix.rows).toHaveLength(1)
        expect(matrix.rows[0].cells.map(({ domain, mentioning, place }) => [domain, mentioning, place])).toEqual([
            ['example.com', 4, 2],
            ['rival.io', 6, 1.5],
            ['acme.io', 0, null],
        ])
        expect(matrix.rows[0].cells[2].answers).toEqual(10)
    })

    it.each([
        [0, 0],
        [0.19, 0],
        [0.2, 1],
        [0.55, 2],
        [0.99, 4],
        [1, 4],
    ])('shades visibility %s on the 0 to 100%% steps as %s', (visibility, heat) => {
        expect(visibilityHeat(visibility)).toEqual(heat)
    })

    it.each([
        [1, 4],
        [1.5, 4],
        [2, 3],
        [3.2, 2],
        [4.9, 1],
        [7, 0],
        [null, null],
    ])('shades place %s as %s, the best place strongest', (place, heat) => {
        expect(placeHeat(place)).toEqual(heat)
    })

    it.each([
        ['visibility' as const, { heat: 2, label: '40%', tooltip: 'Visible in 4 of 10 answers' }],
        ['position' as const, { heat: 3, label: '#2', tooltip: 'Average over 4 answers that name it, of 10' }],
    ])('shows the %s of a cell with its n in the tooltip', (metric, view) => {
        const matrix = brandTopicMatrix({
            competitors_confirmed: false,
            brands: [brand('example.com', true, 0.4)],
            topic_brands: [cell('Pricing', 'example.com', 10, 4, 2)],
        })

        expect(withSpaces(brandTopicCellView(matrix.rows[0].cells[0], metric))).toEqual(view)
    })

    it.each([
        ['visibility' as const, -1 as const, ['Replay', 'Pricing', 'Funnels', 'Alerts']],
        ['visibility' as const, 1 as const, ['Funnels', 'Pricing', 'Replay', 'Alerts']],
        ['position' as const, -1 as const, ['Pricing', 'Replay', 'Funnels', 'Alerts']],
        ['position' as const, 1 as const, ['Funnels', 'Replay', 'Pricing', 'Alerts']],
    ])('sorts a brand column by %s in order %s with its blank cells last', (metric, order, topics) => {
        const matrix = brandTopicMatrix({
            competitors_confirmed: false,
            brands: [brand('example.com', true, 0.4), brand('rival.io', false, 0.3)],
            topic_brands: [
                cell('Pricing', 'example.com', 10, 4, 1.2),
                cell('Replay', 'example.com', 10, 8, 2),
                cell('Funnels', 'example.com', 10, 1, 4),
                cell('Alerts', 'rival.io', 10, 5, 1),
            ],
        })

        expect(sortBrandTopicRows(matrix.rows, 0, metric, order).map((row) => row.topic)).toEqual(topics)
    })

    it('shows a brand the text never names as a blank position', () => {
        const matrix = brandTopicMatrix({
            competitors_confirmed: false,
            brands: [brand('example.com', true, 0.4)],
            topic_brands: [cell('Pricing', 'example.com', 10, 0, null)],
        })

        expect(withSpaces(brandTopicCellView(matrix.rows[0].cells[0], 'position'))).toEqual({
            heat: null,
            label: '-',
            tooltip: 'Not named in the text of 10 answers',
        })
    })
})
