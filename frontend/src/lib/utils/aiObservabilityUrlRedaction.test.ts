import type { CaptureResult } from 'posthog-js'

import { redactAIObservabilityUrls } from './aiObservabilityUrlRedaction'

const SECRET = 'jane@example.com sk-test-not-a-key'

describe('redactAIObservabilityUrls', () => {
    it('keeps customer text out of every URL an event carries', () => {
        const text = encodeURIComponent(SECRET)
        const filters = encodeURIComponent(JSON.stringify([{ key: 'email', value: SECRET }]))
        const page = `https://us.posthog.com/project/1/ai-observability/traces?date_from=-7d&error=${text}&tool=${text}&failed_tool=${text}&filters=${filters}&trace_search=${text}`
        const reviews = `/project/1/ai-observability/reviews?review_search=${text}`
        const errors = `/project/1/ai-observability/errors?error_search=${text}&error=${text}`
        const tools = `/project/1/ai-observability/tools?tool_search=${text}#tool=${text}`
        const request = `https://us.posthog.com/api/projects/1/ai_observability/errors/?search=${text}&properties=${filters}&group_key=${text}&limit=50`
        // The server's key of the message jane@example.com: unpadded base64url.
        const key = 'amFuZUBleGFtcGxlLmNvbQ'
        const failure = `/api/projects/1/ai_observability/errors/${key}/?date_from=-7d`
        const tool = `/api/projects/1/ai_observability/tools/${key}/`
        const login = `https://us.posthog.com/login?next=${encodeURIComponent(page)}`

        const event = redactAIObservabilityUrls({
            uuid: 'event',
            event: 'llma traces list loaded',
            properties: {
                $current_url: page,
                $referrer: login,
                $prev_pageview_pathname: reviews,
                pathname: failure,
                tool_pathname: tool,
                slashed_url: '/project/1/ai-observability/traces?error=openai/api-key-invalid&date_from=-7d',
                quoted_url: "/project/1/ai-observability/traces?error=Can't%20connect%20to%20jane&date_from=-7d",
                $heatmap_data: { [page]: [{ x: 1, y: 2 }] },
                $elements_chain: `a:attr__href="${errors}";text="View"`,
                $elements: [{ tag_name: 'a', attr__href: tools }],
                $snapshot_data: [
                    { type: 6, data: { plugin: 'rrweb/network@1', payload: { requests: [{ name: request }] } } },
                ],
            },
            $set_once: { $initial_current_url: page },
        })

        const captured = JSON.stringify(event)
        expect(captured).not.toContain(text)
        expect(captured).not.toContain(key)
        expect(event?.properties.slashed_url).toBe('/project/1/ai-observability/traces?error=redacted&date_from=-7d')
        expect(event?.properties.quoted_url).toBe('/project/1/ai-observability/traces?error=redacted&date_from=-7d')
        expect(Object.values(event?.properties.$heatmap_data)).toEqual([[{ x: 1, y: 2 }]])
        expect(event?.properties.pathname).toBe('/api/projects/1/ai_observability/errors/redacted/?date_from=-7d')
        expect(captured).not.toContain(encodeURIComponent(text))
        expect(event?.properties.$current_url).toBe(
            'https://us.posthog.com/project/1/ai-observability/traces?date_from=-7d&error=redacted&tool=redacted&failed_tool=redacted&filters=redacted&trace_search=redacted'
        )
    })

    it('leaves the same parameters of other products alone', () => {
        const event: CaptureResult = {
            uuid: 'event',
            event: '$pageview',
            properties: { $current_url: '/oauth/callback?error=access_denied' },
        }

        expect(redactAIObservabilityUrls(event)).toEqual(event)
    })
})
