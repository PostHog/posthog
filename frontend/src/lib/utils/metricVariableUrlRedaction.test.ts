import { redactMetricVariableUrl, redactMetricVariableUrls } from './metricVariableUrlRedaction'

const filters = encodeURIComponent(
    JSON.stringify({ metricVariables: [{ name: 'env', query: "SELECT 'private_value'", current: { values: ['a'] } }] })
)

describe('redactMetricVariableUrl', () => {
    it.each([
        [
            'an insight link',
            `https://us.posthog.com/insights/abc?filters_override=${filters}#x`,
            'https://us.posthog.com/insights/abc',
        ],
        [
            'a dashboard',
            `https://us.posthog.com/dashboard/1?query_filters=${filters}`,
            'https://us.posthog.com/dashboard/1',
        ],
        [
            'a login redirect',
            `https://us.posthog.com/login?next=${encodeURIComponent(`/dashboard/1?query_filters=${filters}`)}`,
            'https://us.posthog.com/login',
        ],
        ['a BI selection', '/dashboard/1#bi_filter=%7B%22country%22%3A%22US%22%7D', '/dashboard/1'],
        ['a BI redirect', '/login?next=%2Fdashboard%2F1%23bi_filter%3Dvalue', '/login'],
        ['an autocaptured BI link', 'a:attr__href="/dashboard/1#bi_filter=value"', ''],
        [
            'a metric prefill',
            '/data-catalog/metrics/new#metric_prefill=%7B%22sql%22%3A%22SELECT%201%22%7D',
            '/data-catalog/metrics/new',
        ],
        ['an autocaptured metric prefill link', 'a:attr__href="/data-catalog/metrics/new#metric_prefill=value"', ''],
        ['an encoded notebook app link', '/login?next=%2Fnotebooks%2Fabc%23appView%3Dvalue', '/login'],
        ['a relative link', `/insights/abc?filters_override=${filters}`, '/insights/abc'],
        ['an element chain', `a:attr__href="/insights/abc?filters_override=${filters}"`, ''],
        [
            'an absolute login link',
            'https://us.posthog.com/login?next=%2Freset%2Fsecret#step',
            'https://us.posthog.com/login',
        ],
        ['a relative login link', '/login?next=%2Freset%2Fsecret#step', '/login'],
        ['a login subpath', '/login/reset?token=secret', '/login/reset'],
        ['a login element chain', 'a:attr__href="/login?next=%2Freset%2Fsecret"', ''],
        ['an uppercase login link', '/LOGIN?next=%2Freset%2Fsecret', '/LOGIN'],
        ['a protocol-relative login link', '//us.posthog.com/login?next=secret', '//us.posthog.com/login'],
        ['a login link inside text', 'Continue at https://us.posthog.com/login?next=secret to proceed', ''],
        ['a password reset link', 'https://us.posthog.com/reset/user-uuid/secret', 'https://us.posthog.com/reset'],
        ['a two-factor reset link', '/reset_2fa/user-uuid/secret?next=x', '/reset_2fa'],
        ['an email verification link', '/verify_email/user-uuid/secret', '/verify_email'],
        ['a reset link element chain', 'a:attr__href="/reset/user-uuid/secret"', ''],
        ['an invite link', 'https://us.posthog.com/signup/invite-id', 'https://us.posthog.com/signup'],
        ['an invite link with a query', '/signup/invite-id?next=x', '/signup'],
        ['an invite request', 'https://us.posthog.com/api/signup/invite-id/', 'https://us.posthog.com/api/signup'],
        ['a reset validation request', '/api/reset/user-uuid/?token=secret', '/api/reset/user-uuid/'],
        ['a two-factor reset validation request', '/api/reset_2fa/user-uuid?token=secret', '/api/reset_2fa/user-uuid'],
    ])('keeps only the path of %s', (_name, text, expected) => {
        expect(redactMetricVariableUrl(text)).toBe(expected)
    })

    it.each([
        `https://us.posthog.com/dashboard/1?query_filters=${filters}`,
        `https://us.posthog.com/dashboard/1#bi_filter=${encodeURIComponent(JSON.stringify({ record: { country: 'private_value' } }))}`,
        `https://us.posthog.com/project/1/notebooks/abc?view=app#appView=${encodeURIComponent(JSON.stringify({ inputs: { account: 'private_value' } }))}`,
    ])('redacts every property of an event containing %s', (url) => {
        const event = redactMetricVariableUrls({
            event: '$pageview',
            properties: {
                $current_url: url,
                $session_entry_url: url,
                $elements: [{ tag_name: 'a', attr__href: url.replace('https://us.posthog.com', '') }],
                $elements_chain: `a:attr__href="${url}"`,
            },
        } as any)

        expect(JSON.stringify(event)).not.toContain('private_value')
    })

    it('redacts a URL deep inside a replay snapshot', () => {
        const href = `/insights/abc?filters_override=${filters}`
        const link = { type: 2, tagName: 'a', attributes: { href }, childNodes: [] }
        const page = { type: 0, childNodes: [{ type: 2, childNodes: [{ type: 2, childNodes: [link] }] }] }
        const snapshot = { type: 2, data: { node: page } }

        const event = redactMetricVariableUrls({
            event: '$snapshot',
            properties: { $snapshot_data: [snapshot] },
        } as any)

        expect(JSON.stringify(event)).not.toContain('private_value')
        expect(
            event!.properties.$snapshot_data[0].data.node.childNodes[0].childNodes[0].childNodes[0].attributes.href
        ).toBe('/insights/abc')
    })

    it('leaves an event without metric variables as the same objects', () => {
        const properties = { $snapshot_data: [{ data: { payload: { requests: [{ name: '/api/x' }] } } }] }

        expect(redactMetricVariableUrls({ event: '$snapshot', properties } as any)!.properties).toBe(properties)
    })

    it('leaves the requests that carry metric variable data out of a replay snapshot', () => {
        const kept = { name: '/api/environments/1/insights/', requestBody: '{"name":"Signups"}' }
        const requests = [
            kept,
            { name: `/api/environments/1/insights/?filters_override=${filters}` },
            { name: '/api/environments/1/metrics/variable_options/', requestBody: '{"query":"SELECT 1"}' },
            { name: '/api/projects/1/data_catalog/usage/latest/', responseBody: '{"payload":{"uncovered":[]}}' },
            { name: '/api/projects/1/data_catalog/metrics/signups/usage/', responseBody: '{"adjusted_runs":[]}' },
            { name: '/api/dashboards/1', requestBody: JSON.stringify({ filters: { metricVariables: [] } }) },
        ]
        const snapshot = { type: 6, data: { plugin: 'rrweb/network@1', payload: { requests } } }

        const event = redactMetricVariableUrls({
            event: '$snapshot',
            properties: { $snapshot_data: [snapshot] },
        } as any)

        expect(event!.properties.$snapshot_data[0].data.payload.requests).toEqual([kept])
    })

    it('leaves a URL without metric variables as it is', () => {
        const url = 'https://us.posthog.com/dashboard/1?query_filters=%7B%22date_from%22%3A%22-7d%22%7D'

        expect(redactMetricVariableUrl(url)).toBe(url)
    })

    it.each([
        ['a lookalike path', '/login-help?next=visible'],
        ['a nested login path', '/api/login?next=visible'],
        ['a login path in a query', 'https://us.posthog.com/dashboard?next=/login?visible'],
        ['many quoted login paths without a query', '"/login/'.repeat(100_000)],
        ['many bracketed login paths without a query', '(/login/'.repeat(100_000)],
        ['a verify email page without a token', '/verify_email/user-uuid'],
        ['a reset path that is not the first segment', '/dashboard/reset/a/b'],
        ['many quoted reset paths without a token', '"/reset/'.repeat(100_000)],
        ['the signup page', '/signup'],
        ['the signup page with a trailing slash', '/signup/'],
        ['a signup precheck request', '/api/signup/precheck'],
        ['a signup precheck request with a slash', '/api/signup/precheck/'],
        ['a resend invite request', '/api/signup/resend-invite'],
        ['a reset request without a token', '/api/reset/'],
        ['many quoted signup paths without an id', '"/signup/'.repeat(100_000)],
    ])('leaves a non-login URL unchanged: %s', (_name, url) => {
        expect(redactMetricVariableUrl(url)).toBe(url)
    })

    it('redacts login URLs in every event property', () => {
        const url = 'https://us.posthog.com/login?next=%2Freset%2Fsecret'
        const sharedLink = { attr__href: '/login?token=secret' }
        const event = redactMetricVariableUrls({
            event: 'login form ready',
            properties: { $current_url: url, $session_entry_url: url, $elements: [sharedLink, sharedLink] },
            $set: { login_url: url },
            $set_once: { first_login_url: url },
        } as any)

        expect(JSON.stringify(event)).not.toContain('secret')
        expect(event!.properties.$current_url).toBe('https://us.posthog.com/login')
    })
})
