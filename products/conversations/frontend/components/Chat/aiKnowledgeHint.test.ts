import type { ChatMessage } from '../../types'
import { aiKnowledgeHintReason } from './aiKnowledgeHint'

describe('aiKnowledgeHintReason', () => {
    const base: Pick<
        ChatMessage,
        'authorType' | 'isPrivate' | 'automatedUpdate' | 'persistAs' | 'citations' | 'confidence'
    > = {
        authorType: 'AI',
        isPrivate: true,
        persistAs: 'reply',
        citations: ['https://example.com/docs/sdk'],
        confidence: 0.8,
    }

    it.each([
        ['a cited, confident draft', {}, null],
        ['a draft without citations', { citations: [] }, 'no_sources'],
        ['a draft with only blank citations', { citations: [' '] }, 'no_sources'],
        ['a note that never stored citations', { citations: undefined }, 'no_sources'],
        ['a cited draft below the threshold', { confidence: 0.49 }, 'low_confidence'],
        ['a cited draft at the threshold', { confidence: 0.5 }, null],
        ['a cited note without a confidence score', { confidence: undefined }, null],
        ['findings without citations', { persistAs: 'findings' as const, citations: [] }, 'no_sources'],
        ['a clarifying question', { persistAs: 'clarification' as const, citations: [], confidence: 0.2 }, null],
        ['a public reply the customer can see', { isPrivate: false, citations: [] }, null],
        ['a teammate note', { authorType: 'human' as const, citations: [] }, null],
        ['an automated update', { automatedUpdate: true, citations: [] }, null],
    ])('%s', (_name, overrides, expected) => {
        expect(aiKnowledgeHintReason({ ...base, ...overrides })).toBe(expected)
    })
})
