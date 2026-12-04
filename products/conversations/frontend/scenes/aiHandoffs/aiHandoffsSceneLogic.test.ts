import { type AiHandoffsFilters, handoffListParams } from './aiHandoffsSceneLogic'

const NO_FILTERS: AiHandoffsFilters = { reason: 'all', assignee: [], channel: 'all', priority: [], search: '' }
const ALWAYS_SENT = { order_by: 'updated_at', limit: 20 }

describe('aiHandoffsSceneLogic', () => {
    test.each([
        [
            'no filters asks for every reason and sends no other filter',
            NO_FILTERS,
            1,
            { ...ALWAYS_SENT, ai_handoff: 'reply_ready,question_ready,needs_answer', offset: 0 },
        ],
        [
            'one reason',
            { ...NO_FILTERS, reason: 'needs_answer' as const },
            1,
            { ...ALWAYS_SENT, ai_handoff: 'needs_answer', offset: 0 },
        ],
        [
            'every filter set, on page 3',
            {
                reason: 'reply_ready' as const,
                assignee: ['me' as const, { type: 'user' as const, id: 7 }],
                channel: 'email' as const,
                priority: ['high' as const, 'critical' as const],
                search: 'refund',
            },
            3,
            {
                ...ALWAYS_SENT,
                ai_handoff: 'reply_ready',
                assignee: 'me,user:7',
                channel_source: 'email',
                priority: 'high,critical',
                search: 'refund',
                offset: 40,
            },
        ],
    ])('%s', (_name, filters, page, expected) => {
        expect(handoffListParams(filters, page)).toEqual(expected)
    })
})
