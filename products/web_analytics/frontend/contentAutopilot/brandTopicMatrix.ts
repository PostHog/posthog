import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'

import type { AEOPromptSetRankingsApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { positionLabel } from './promptReport'
import { ENGINE_TOPIC_HEAT_STEPS } from './promptsOverview'
import { formatShare } from './shares'

/** What the matrix cells show: the share of answers naming the brand, or its average place in the answer text. */
export type BrandTopicMetric = 'visibility' | 'position'

export interface BrandTopicColumn {
    domain: string
    label: string
    isTarget: boolean
}

export interface BrandTopicCell {
    topic: string
    domain: string
    label: string
    answers: number
    mentioning: number
    visibility: number | null
    placed: number
    place: number | null
}

export interface BrandTopicRow {
    topic: string
    answers: number
    cells: BrandTopicCell[]
}

export interface BrandTopicMatrix {
    brands: BrandTopicColumn[]
    rows: BrandTopicRow[]
}

export interface BrandTopicCellView {
    heat: number | null
    label: string
    tooltip: string
}

/** The brands of the rankings as columns, your brand first and the rest by visibility, and their topics as rows. */
export const brandTopicMatrix = (
    rankings: Pick<AEOPromptSetRankingsApi, 'brands' | 'topic_brands' | 'competitors_confirmed'>
): BrandTopicMatrix => {
    const ordered = [
        ...rankings.brands.filter((brand) => brand.is_target),
        ...rankings.brands.filter((b) => !b.is_target),
    ]
    const brands = ordered.map((brand) => ({
        domain: brand.domain,
        label: rankings.competitors_confirmed && !brand.is_target ? brand.name : brand.domain,
        isTarget: brand.is_target,
    }))
    const byTopic = new Map<string, Map<string, AEOPromptSetRankingsApi['topic_brands'][number]>>()
    for (const cell of rankings.topic_brands) {
        const cells = byTopic.get(cell.topic) ?? new Map()
        cells.set(cell.domain, cell)
        byTopic.set(cell.topic, cells)
    }
    const rows = [...byTopic.entries()].map(([topic, cells]) => {
        const answers = cells.values().next().value?.answers ?? 0
        return {
            topic,
            answers,
            cells: brands.map(({ domain, label }): BrandTopicCell => {
                const cell = cells.get(domain)
                return {
                    topic,
                    domain,
                    label,
                    answers,
                    mentioning: cell?.answers_mentioning ?? 0,
                    visibility: cell ? cell.visibility : null,
                    placed: cell?.answers_placed ?? 0,
                    place: cell?.average_place ?? null,
                }
            }),
        }
    })
    return { brands, rows }
}

// A lower place is better, so it is negated to sort with visibility.
const cellScore = (cell: BrandTopicCell, metric: BrandTopicMetric): number | null =>
    metric === 'visibility' ? cell.visibility : cell.place === null ? null : -cell.place

/** The rows by one brand's cells, best first when `order` is -1, and blank cells last in both orders. */
export const sortBrandTopicRows = (
    rows: BrandTopicRow[],
    brandIndex: number,
    metric: BrandTopicMetric,
    order: 1 | -1
): BrandTopicRow[] =>
    [...rows].sort((a, b) => {
        const left = cellScore(a.cells[brandIndex], metric)
        const right = cellScore(b.cells[brandIndex], metric)
        if (left === null || right === null) {
            return left === right ? 0 : left === null ? 1 : -1
        }
        return (left - right) * order
    })

/** A share's shade on the same 0 to 100% steps as the engine and topic heatmap. */
export const visibilityHeat = (visibility: number | null): number | null =>
    visibility === null ? null : Math.min(ENGINE_TOPIC_HEAT_STEPS - 1, Math.floor(visibility * ENGINE_TOPIC_HEAT_STEPS))

// The upper bound of each place step, best first: named first is the strongest shade, fifth or later the lightest.
const PLACE_STEPS = [1.5, 2.5, 3.5, 5]

/** A place's shade: lower places are better, so they get the stronger shades. */
export const placeHeat = (place: number | null): number | null => {
    if (place === null) {
        return null
    }
    const step = PLACE_STEPS.findIndex((bound) => place <= bound)
    return step === -1 ? 0 : ENGINE_TOPIC_HEAT_STEPS - 1 - step
}

export const brandTopicCellView = (cell: BrandTopicCell, metric: BrandTopicMetric): BrandTopicCellView => {
    if (cell.answers === 0) {
        return { heat: null, label: '-', tooltip: 'No answers' }
    }
    if (metric === 'visibility') {
        return {
            heat: visibilityHeat(cell.visibility),
            label: cell.visibility === null ? '-' : formatShare(cell.visibility),
            tooltip: `Visible in ${humanFriendlyNumber(cell.mentioning)} of ${pluralize(cell.answers, 'answer')}`,
        }
    }
    return cell.place === null
        ? { heat: null, label: '-', tooltip: `Not named in the text of ${pluralize(cell.answers, 'answer')}` }
        : {
              heat: placeHeat(cell.place),
              label: positionLabel(cell.place),
              tooltip: `Average over ${pluralize(cell.placed, 'answer')} that name it, of ${humanFriendlyNumber(cell.answers)}`,
          }
}
