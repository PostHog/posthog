import type { HogFlow } from './hogflows/types'
import { prepareWorkflowDuplicate } from './workflowDuplication'

describe('prepareWorkflowDuplicate', () => {
    it('removes server-owned identity, product ownership, transactional email and reserved step ids', () => {
        const workflow = {
            id: 'workflow-id',
            team_id: 1,
            name: 'Loop workflow',
            status: 'active',
            created_at: '2026-09-01T00:00:00Z',
            updated_at: '2026-09-01T00:00:00Z',
            origin_product: 'loops',
            actions: [
                {
                    id: 'receipt',
                    type: 'function_email',
                    config: {
                        template_id: 'template-email',
                        message_category_id: 'c1',
                        message_category_type: 'transactional',
                    },
                },
                {
                    id: 'news',
                    type: 'function_email',
                    config: { message_category_id: 'c2', message_category_type: 'marketing' },
                },
                {
                    id: 'transactional_push',
                    type: 'function_push',
                    config: { message_category_id: 'c3', message_category_type: 'transactional' },
                },
                { id: 'transactional_push_copy', type: 'exit', config: {} },
                {
                    id: 'generic',
                    type: 'function',
                    config: { template_id: 'template-email', message_category_type: 'transactional' },
                },
            ],
            edges: [{ from: 'receipt', to: 'transactional_push', type: 'continue' }],
        } as unknown as HogFlow

        expect(prepareWorkflowDuplicate(workflow)).toEqual({
            name: 'Loop workflow (copy)',
            status: 'draft',
            actions: [
                { id: 'receipt', type: 'function_email', config: { template_id: 'template-email' } },
                {
                    id: 'news',
                    type: 'function_email',
                    config: { message_category_id: 'c2', message_category_type: 'marketing' },
                },
                {
                    id: 'transactional_push_copy_2',
                    type: 'function_push',
                    config: { message_category_id: 'c3', message_category_type: 'transactional' },
                },
                { id: 'transactional_push_copy', type: 'exit', config: {} },
                { id: 'generic', type: 'function', config: { template_id: 'template-email' } },
            ],
            edges: [{ from: 'receipt', to: 'transactional_push_copy_2', type: 'continue' }],
        })
    })
})
