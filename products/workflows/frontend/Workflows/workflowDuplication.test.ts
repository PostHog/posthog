import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { HogFlow } from './hogflows/types'
import { prepareWorkflowDuplicate } from './workflowDuplication'

const PROJECT_ID = '997'
const MARKETING_ID = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
const TRANSACTIONAL_ID = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c'
const FAILING_ID = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d'

function workflowWith(actions: unknown[], edges: unknown[] = []): HogFlow {
    return {
        id: 'workflow-id',
        team_id: 1,
        name: 'Loop workflow',
        status: 'active',
        created_at: '2026-09-01T00:00:00Z',
        updated_at: '2026-09-01T00:00:00Z',
        origin_product: 'loops',
        actions,
        edges,
    } as unknown as HogFlow
}

function emailStep(config: Record<string, unknown>): Record<string, unknown> {
    return { id: 'news', type: 'function_email', config: { template_id: 'template-email', ...config } }
}

describe('prepareWorkflowDuplicate', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/messaging_categories/:id/': ({ params }) => {
                    if (params.team_id !== PROJECT_ID) {
                        return [404, { detail: 'Not found.' }]
                    }
                    if (params.id === FAILING_ID) {
                        return [500, { detail: 'Simulated outage' }]
                    }
                    const categoryType = { [MARKETING_ID]: 'marketing', [TRANSACTIONAL_ID]: 'transactional' }[
                        params.id as string
                    ]
                    return categoryType
                        ? [200, { id: params.id, category_type: categoryType }]
                        : [404, { detail: 'Not found.' }]
                },
            },
        })
        initKeaTests()
    })

    it('removes server-owned identity, product ownership, transactional email and reserved step ids', async () => {
        const workflow = workflowWith(
            [
                {
                    id: 'receipt',
                    type: 'function_email',
                    config: {
                        template_id: 'template-email',
                        message_category_id: TRANSACTIONAL_ID,
                        message_category_type: 'transactional',
                    },
                },
                emailStep({ message_category_id: MARKETING_ID, message_category_type: 'marketing' }),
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
            [{ from: 'receipt', to: 'transactional_push', type: 'continue' }]
        )

        expect(await prepareWorkflowDuplicate(workflow, PROJECT_ID)).toEqual({
            name: 'Loop workflow (copy)',
            status: 'draft',
            actions: [
                { id: 'receipt', type: 'function_email', config: { template_id: 'template-email' } },
                emailStep({ message_category_id: MARKETING_ID, message_category_type: 'marketing' }),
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

    it.each([
        {
            case: 'keeps a marketing category stored without its type',
            config: { message_category_id: MARKETING_ID },
            copied: { message_category_id: MARKETING_ID, message_category_type: 'marketing' },
        },
        {
            case: 'stores a hyphenless category id in its canonical form',
            config: { message_category_id: MARKETING_ID.replace(/-/g, ''), message_category_type: 'marketing' },
            copied: { message_category_id: MARKETING_ID, message_category_type: 'marketing' },
        },
        {
            case: 'drops a transactional category stored without its type',
            config: { message_category_id: TRANSACTIONAL_ID },
            copied: {},
        },
        {
            case: 'drops a category that became transactional after the step saved it',
            config: { message_category_id: TRANSACTIONAL_ID, message_category_type: 'marketing' },
            copied: {},
        },
        {
            case: 'keeps a category that became marketing after a transactional step saved it',
            config: { message_category_id: MARKETING_ID, message_category_type: 'transactional' },
            copied: { message_category_id: MARKETING_ID, message_category_type: 'marketing' },
        },
        {
            case: 'drops a deleted category',
            config: { message_category_id: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5e', message_category_type: 'marketing' },
            copied: {},
        },
    ])('$case', async ({ config, copied }) => {
        const duplicate = await prepareWorkflowDuplicate(workflowWith([emailStep(config)]), PROJECT_ID)

        expect(duplicate.actions).toEqual([emailStep(copied)])
    })

    it('fails when a category lookup fails for another reason', async () => {
        const workflow = workflowWith([emailStep({ message_category_id: FAILING_ID })])

        await expect(prepareWorkflowDuplicate(workflow, PROJECT_ID)).rejects.toBeTruthy()
    })
})
