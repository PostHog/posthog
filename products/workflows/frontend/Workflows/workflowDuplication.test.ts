import type { HogFlow } from './hogflows/types'
import { holdsMaskedSecret, prepareWorkflowDuplicate } from './workflowDuplication'

describe('workflowDuplication', () => {
    it('removes server-owned identity and product ownership fields', () => {
        const workflow = {
            id: 'workflow-id',
            team_id: 1,
            name: 'Loop workflow',
            status: 'active',
            created_at: '2026-09-01T00:00:00Z',
            updated_at: '2026-09-01T00:00:00Z',
            origin_product: 'loops',
            actions: [],
        } as unknown as HogFlow

        expect(prepareWorkflowDuplicate(workflow)).toEqual({
            name: 'Loop workflow (copy)',
            status: 'draft',
            actions: [],
        })
    })

    it.each([
        ['a masked secret input', { actions: [{ config: { inputs: { api_key: { secret: true } } } }] }, true],
        [
            'masked secret headers',
            { trigger: { inputs: { headers: { secret: true, value: { Authorization: '••••' } } } } },
            true,
        ],
        [
            'a schema that marks a field secret',
            { inputs_schema: [{ key: 'api_key', type: 'string', secret: true }] },
            false,
        ],
        ['plain inputs', { actions: [{ config: { inputs: { url: { value: 'https://example.com' } } } }] }, false],
    ])('holdsMaskedSecret finds %s', (_, workflow, expected) => {
        expect(holdsMaskedSecret(workflow)).toBe(expected)
    })
})
