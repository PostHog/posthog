import { Link } from 'lib/lemon-ui/Link'

import { linkifyCustomerTaskDescription } from './linkifyCustomerTaskDescription'

describe('linkifyCustomerTaskDescription', () => {
    const links = (description: string): { to: string; label: unknown }[] =>
        linkifyCustomerTaskDescription(description)
            .filter((part) => part.type === Link)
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
        [
            'shows the URL when a URL label names another host',
            '<https://attacker.example/login|https://us.posthog.com/project/2/settings>',
            [{ to: 'https://attacker.example/login', label: 'https://attacker.example/login' }],
        ],
        [
            'shows the URL when a label names another path on the same host',
            '<https://us.posthog.com/logout|us.posthog.com/project/…/tasks>',
            [{ to: 'https://us.posthog.com/logout', label: 'https://us.posthog.com/logout' }],
        ],
        [
            'shows the URL when a shortened label hides the rest of the host',
            '<https://us.posthog.com.attacker.example/tasks|us.posthog.com…/tasks>',
            [
                {
                    to: 'https://us.posthog.com.attacker.example/tasks',
                    label: 'https://us.posthog.com.attacker.example/tasks',
                },
            ],
        ],
        [
            'shows the URL when a label names another host in prose',
            '<https://attacker.example/login|Open us.posthog.com settings>',
            [{ to: 'https://attacker.example/login', label: 'https://attacker.example/login' }],
        ],
        [
            'shows the URL when a label names another host with full-width dots',
            '<https://attacker.example/login|us\u3002posthog\u3002com>',
            [{ to: 'https://attacker.example/login', label: 'https://attacker.example/login' }],
        ],
        ['ignores non-http schemes', 'javascript:alert(1) and <javascript:alert(1)|x>', []],
        ['leaves plain text alone', 'Just a note', []],
    ])('%s', (_name, description, expected) => {
        expect(links(description)).toEqual(expected)
    })

    it('scans a run of unclosed Slack-style openers in linear time', () => {
        expect(links('<https://a|'.repeat(32000))).toHaveLength(32000)
    })

    it.each(['us\u2024posthog\u2024com/settings', 'us\uFE52posthog\uFE52com', 'us . posthog . com', 'Open settings'])(
        'shows the URL when the label has no recognized hostname: %s',
        (label) => {
            expect(links(`<https://destination.example/path|${label}>`)).toEqual([
                { to: 'https://destination.example/path', label: 'https://destination.example/path' },
            ])
        }
    )

    it('wraps the text around links in elements', () => {
        const parts = linkifyCustomerTaskDescription('before <https://posthog.com|PostHog> after')
        expect(parts.map((part) => [part.type, part.props.children])).toEqual([
            ['span', 'before '],
            [Link, 'https://posthog.com'],
            ['span', ' after'],
        ])
    })
})
