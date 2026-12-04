import {
    WorkflowListRow,
    WorkflowListTag,
    WorkflowTemplateTypeFilter,
    matchesTemplateType,
    templateTypeForListType,
    workflowListTag,
} from './workflowTypeFilters'

describe('workflowTypeFilters', () => {
    test.each<[string, WorkflowListRow, WorkflowListTag]>([
        ['the row kind decides', { kind: 'messaging', actions: [{ type: 'function' }] }, 'messaging'],
        ['a loop kind is a loop', { kind: 'loop', origin_product: 'loops', actions: [] }, 'loop'],
        [
            'an owned kind off this page is automation',
            { kind: 'broadcast', actions: [{ type: 'function_email' }] },
            'automation',
        ],
        [
            'without kind, a loops origin is a loop',
            { origin_product: 'loops', actions: [{ type: 'function_email' }] },
            'loop',
        ],
        ['without kind, an email step is messaging', { actions: [{ type: 'function_email' }] }, 'messaging'],
        [
            'without kind, a generic step on the email template is messaging',
            { actions: [{ type: 'function', config: { template_id: 'template-email' } }] },
            'messaging',
        ],
        ['without kind, a webhook is automation', { actions: [{ type: 'function', config: {} }] }, 'automation'],
    ])('list tag: %s', (_, workflow, expected) => {
        expect(workflowListTag(workflow)).toBe(expected)
    })

    test.each<[string, string[], WorkflowTemplateTypeFilter, boolean]>([
        ['email is messaging', ['trigger', 'function_email'], 'messaging', true],
        ['sms is messaging', ['trigger', 'function_sms'], 'messaging', true],
        ['push is messaging', ['trigger', 'delay', 'function_push'], 'messaging', true],
        ['slack-only is not messaging', ['trigger', 'function:template-slack'], 'messaging', false],
        ['slack-only is automation', ['trigger', 'function:template-slack'], 'automation', true],
        ['generic step on the email template is messaging', ['trigger', 'function:template-email'], 'messaging', true],
        ['generic step on the sms template is not automation', ['function:template-twilio'], 'automation', false],
        ['generic step without a template is automation', ['trigger', 'function'], 'automation', true],
        [
            'slack plus email is not automation',
            ['trigger', 'function:template-slack', 'function_email'],
            'automation',
            false,
        ],
        ['all matches everything', ['trigger', 'function_email'], 'all', true],
    ])('%s', (_, actionTypes, typeFilter, expected) => {
        const actions = actionTypes.map((step) => {
            const [type, templateId] = step.split(':')
            return { type, config: templateId ? { template_id: templateId } : {} } as any
        })
        expect(matchesTemplateType(actions, typeFilter)).toBe(expected)
    })

    test.each([
        ['messaging', 'messaging'],
        ['automation', 'automation'],
        ['loop', 'all'],
        ['all', 'all'],
    ] as const)('list type %s opens templates filtered to %s', (listType, expected) => {
        expect(templateTypeForListType(listType)).toBe(expected)
    })
})
