import type { AEOHeadToHeadApi } from '../generated/api.schemas'
import { headToHeadTopics } from './headToHead'

const topic = (name: string, shared: number, ownFirst: number): AEOHeadToHeadApi['topics'][number] => ({
    topic: name,
    shared_answers: shared,
    own_first: ownFirst,
    own_first_share: ownFirst / shared,
})

describe('headToHead', () => {
    it('hides topics under the minimum shared answers, orders your leads before theirs and keeps no topic last', () => {
        const headToHead: AEOHeadToHeadApi = {
            shared_answers: 26,
            own_first: 13,
            own_first_share: 0.5,
            rival_first: 12,
            topics: [
                topic('Pricing', 4, 1),
                topic('Replay', 10, 8),
                topic('Surveys', 2, 2),
                topic('Flags', 6, 3),
                topic('', 4, 4),
            ],
        }

        const { rows, hidden } = headToHeadTopics(headToHead)

        expect(rows.map((row) => [row.topic, row.shared_answers, row.leader])).toEqual([
            ['Replay', 10, 'own'],
            ['Flags', 6, 'even'],
            ['Pricing', 4, 'rival'],
            ['', 4, 'own'],
        ])
        expect(hidden).toEqual(1)
    })
})
