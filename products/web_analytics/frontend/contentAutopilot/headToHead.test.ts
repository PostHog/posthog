import type { AEOHeadToHeadApi } from '../generated/api.schemas'
import { headToHeadTopics } from './headToHead'

const topic = (
    name: string,
    shared: number,
    ownPlace: number,
    rivalPlace: number
): AEOHeadToHeadApi['topics'][number] => ({
    topic: name,
    shared_answers: shared,
    own_first: 0,
    own_first_share: 0,
    own_average_place: ownPlace,
    rival_average_place: rivalPlace,
})

describe('headToHead', () => {
    it('hides topics under the minimum shared answers, orders your leads before theirs and keeps no topic last', () => {
        const headToHead: AEOHeadToHeadApi = {
            shared_answers: 26,
            own_first: 13,
            own_first_share: 0.5,
            topics: [
                topic('Pricing', 4, 2.5, 1.5),
                topic('Replay', 10, 1.2, 2.4),
                topic('Surveys', 2, 1, 2),
                topic('Flags', 6, 2, 2),
                topic('', 4, 1, 3),
            ],
        }

        const { rows, hidden } = headToHeadTopics(headToHead)

        expect(rows.map((row) => [row.topic, row.order.map(({ side, place }) => `${side} ${place}`)])).toEqual([
            ['Replay', ['own 1.2', 'rival 2.4']],
            ['Flags', ['own 2', 'rival 2']],
            ['Pricing', ['rival 1.5', 'own 2.5']],
            ['', ['own 1', 'rival 3']],
        ])
        expect(hidden).toEqual(1)
    })
})
