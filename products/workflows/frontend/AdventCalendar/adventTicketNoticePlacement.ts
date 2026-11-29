import { AdventPoint } from './adventGraph'

export interface AdventNoticeBox {
    left: number
    top: number
    right: number
    bottom: number
}

export interface AdventNoticeMeasures {
    stage: { width: number; height: number }
    notice: { width: number; height: number }
    present: AdventPoint | null
    card: AdventNoticeBox | null
}

const EDGE_GAP = 8
const RISE = 40

function clearOfCard({ stage, notice, card }: AdventNoticeMeasures, at: AdventPoint): number {
    const reach = notice.height + RISE
    const half = notice.width / 2
    if (
        !card ||
        card.bottom <= at.y - reach ||
        card.top >= at.y ||
        card.right <= at.x - half ||
        card.left >= at.x + half
    ) {
        return at.y
    }
    const above = card.top - EDGE_GAP
    const below = card.bottom + EDGE_GAP + reach
    return above >= reach ? above : below <= stage.height ? below : at.y
}

export function adventTicketNoticePlacement(measures: AdventNoticeMeasures): AdventPoint {
    const { stage, notice, present } = measures
    const half = notice.width / 2 + EDGE_GAP
    const at = present
        ? { x: Math.max(half, Math.min(present.x, stage.width - half)), y: present.y }
        : { x: stage.width / 2, y: stage.height - EDGE_GAP }
    return { x: at.x, y: clearOfCard(measures, at) }
}
