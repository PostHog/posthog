import { isValidElement } from 'react'

import { linkifyCustomerTaskDescription } from './linkifyCustomerTaskDescription'

describe('linkifyCustomerTaskDescription', () => {
    const links = (description: string): { to: string; label: unknown }[] =>
        linkifyCustomerTaskDescription(description)
            .filter((part): part is JSX.Element => isValidElement(part))
            .map((el) => {
                const props = el.props as { to: string; children: unknown }
                return { to: props.to, label: props.children }
            })

    it.each([
        [
            'links a bare URL',
            'see https://us.posthog.com/project/2/tasks now',
            [{ to: 'https://us.posthog.com/project/2/tasks', label: 'https://us.posthog.com/project/2/tasks' }],
        ],
        [
            'strips trailing punctuation',
            'open https://posthog.com/docs.',
            [{ to: 'https://posthog.com/docs', label: 'https://posthog.com/docs' }],
        ],
        [
            'keeps balanced parentheses in a bare URL',
            'see https://en.wikipedia.org/wiki/Function_(mathematics).',
            [
                {
                    to: 'https://en.wikipedia.org/wiki/Function_(mathematics)',
                    label: 'https://en.wikipedia.org/wiki/Function_(mathematics)',
                },
            ],
        ],
        [
            'strips an unmatched closing parenthesis from a bare URL',
            '(see https://posthog.com/docs)',
            [{ to: 'https://posthog.com/docs', label: 'https://posthog.com/docs' }],
        ],
        ['does not link a scheme with no host', 'https://. and https://)', []],
        [
            'uses the label of a Slack-style link',
            'see <https://us.posthog.com/project/2/tasks|us.posthog.com/project/…/tasks>',
            [{ to: 'https://us.posthog.com/project/2/tasks', label: 'us.posthog.com/project/…/tasks' }],
        ],
        [
            'uses the URL for a Slack-style link without a label',
            '<https://posthog.com>',
            [{ to: 'https://posthog.com', label: 'https://posthog.com' }],
        ],
        ['ignores non-http schemes', 'javascript:alert(1) and <javascript:alert(1)|x>', []],
        ['leaves plain text alone', 'Just a note', []],
    ])('%s', (_name, description, expected) => {
        expect(links(description)).toEqual(expected)
    })

    it('scans a run of unclosed Slack-style openers in linear time', () => {
        expect(links('<https://a|'.repeat(32000))).toHaveLength(32000)
    })

    it('keeps the text around links', () => {
        const parts = linkifyCustomerTaskDescription('before <https://posthog.com|PostHog> after')
        expect(parts[0]).toBe('before ')
        expect(parts[2]).toBe(' after')
    })
})
