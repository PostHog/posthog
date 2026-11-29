import { AdventNoticeMeasures, adventTicketNoticePlacement } from './adventTicketNoticePlacement'

const DESKTOP = { width: 1440, height: 900 }
const PHONE = { width: 390, height: 664 }
const NOTICE = { width: 186, height: 22 }
const PRESENT = { x: 1163, y: 710 }

describe('adventTicketNoticePlacement', () => {
    it.each<[string, Partial<AdventNoticeMeasures>, { x: number; y: number }]>([
        ['at the stage bottom on a phone', { stage: PHONE, present: null }, { x: 195, y: 656 }],
        [
            'above a phone card that covers the stage bottom',
            { stage: PHONE, present: null, card: { left: 9, top: 420, right: 381, bottom: 664 } },
            { x: 195, y: 412 },
        ],
        ['at the present on desktop', {}, PRESENT],
        [
            'inside the stage edge when the present sits at it',
            { present: { x: 1430, y: 710 } },
            { x: DESKTOP.width - NOTICE.width / 2 - 8, y: 710 },
        ],
        [
            'above the day 24 card that opens over the present',
            { card: { left: 894, top: 452, right: 1214, bottom: 795 } },
            { x: 1163, y: 444 },
        ],
        [
            'below a desktop card that leaves no room above it',
            { present: { x: 1163, y: 120 }, card: { left: 894, top: 20, right: 1214, bottom: 300 } },
            { x: 1163, y: 370 },
        ],
        [
            'at the present when the card opens below it',
            { card: { left: 894, top: 720, right: 1214, bottom: 890 } },
            PRESENT,
        ],
        [
            'at the present when the card sits beside it',
            { card: { left: 300, top: 452, right: 620, bottom: 795 } },
            PRESENT,
        ],
    ])('places the notice %s', (_, measures, placement) => {
        expect(
            adventTicketNoticePlacement({ stage: DESKTOP, notice: NOTICE, present: PRESENT, card: null, ...measures })
        ).toEqual(placement)
    })
})
