import type { HogRuleApi } from './generated/api.schemas'
import { ruleRows } from './hogRules'

const rule = (id: string, effect: unknown): HogRuleApi => ({
    id,
    text: id,
    created_at: '2026-12-01T00:00:00Z',
    from_task: null,
    effect: effect as HogRuleApi['effect'],
})

describe('ruleRows', () => {
    test.each([
        {
            name: 'a later rule for the same action overrides earlier ones whatever their effect',
            rules: [
                rule('allow-inbox', { Allow: 'user-reply' }),
                rule('ask-slack', { Ask: 'slack-reply' }),
                rule('deny-inbox', { Deny: 'user-reply' }),
                rule('ask-inbox', { Ask: 'user-reply' }),
            ],
            expected: [
                ['Allow', 'user-reply', 'ask-inbox'],
                ['Ask', 'slack-reply', null],
                ['Deny', 'user-reply', 'ask-inbox'],
                ['Ask', 'user-reply', null],
            ],
        },
        {
            name: 'legacy and malformed effects are not permissions and never win',
            rules: [
                rule('deny-flag', { Deny: 'feature-flag-change' }),
                rule('skip', { Skip: { connection: 'slack', channel: null } }),
                rule('unknown', { Notify: 'feature-flag-change' }),
                rule('missing', undefined),
                rule('two', { Allow: 'feature-flag-change', Deny: 'feature-flag-change' }),
                rule('object-kind', { Allow: { kind: 'feature-flag-change' } }),
            ],
            expected: [
                ['Deny', 'feature-flag-change', null],
                [null, null, null],
                [null, null, null],
                [null, null, null],
                [null, null, null],
                [null, null, null],
            ],
        },
    ])('$name', ({ rules, expected }) => {
        expect(
            ruleRows(rules).map(({ permission, overriddenBy }) => [
                permission?.decision ?? null,
                permission?.kind ?? null,
                overriddenBy?.id ?? null,
            ])
        ).toEqual(expected)
    })
})
