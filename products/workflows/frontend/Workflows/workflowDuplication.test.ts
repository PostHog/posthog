import type { HogFlow } from './hogflows/types'
import { prepareWorkflowDuplicate } from './workflowDuplication'

describe('prepareWorkflowDuplicate', () => {
    it('removes server-owned identity, product ownership and transactional categories', () => {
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
            ],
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
            ],
        })
    })
})
