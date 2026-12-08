import type { TraceNodeApi } from '../../frontend/generated/api.schemas'
import { flattenTree, treeRowIndentRem } from './traceTree'

const stats = {
    costUsd: null,
    inputTokens: null,
    outputTokens: null,
    cacheReadTokens: null,
    cacheWriteTokens: null,
    latencyMs: null,
}

function node(id: string, children: TraceNodeApi[] = []): TraceNodeApi {
    return { id, kind: 'span', name: id, label: id, model: null, stats, hasError: false, children }
}

describe('traceTree', () => {
    it('lists every step in reading order with its depth', () => {
        const tree = [node('root', [node('agent', [node('llm-1'), node('tool')]), node('llm-2')])]

        expect(flattenTree(tree).map(({ node, depth }) => `${depth}:${node.id}`)).toEqual([
            '0:root',
            '1:agent',
            '2:llm-1',
            '2:tool',
            '1:llm-2',
        ])
    })

    it.each([
        [0, 0.375],
        [1, 1.125],
        [3, 2.625],
    ])('indents depth %p by %prem, as the web tree row does', (depth, rem) => {
        expect(treeRowIndentRem(depth)).toBe(rem)
    })
})
