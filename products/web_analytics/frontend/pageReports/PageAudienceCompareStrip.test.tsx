import { cleanup, render } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { PageAudienceCompare } from './pageAudienceCompare'
import { PageAudienceCompareStrip } from './PageAudienceCompareStrip'

const COMPARE: PageAudienceCompare = {
    humanVisitors: { current: 40, previous: 32 },
    humanViews: { current: 52, previous: 47 },
    agentClients: { current: 9, previous: 6 },
    agentRequests: { current: 610, previous: 400 },
    agentFamilies: 2,
    agentNames: ['ChatGPT', 'Claude'],
    agentMarkdownRequests: 30,
    agentNotFound: 4,
}

describe('PageAudienceCompareStrip', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('hides the previous numbers while new ones load', () => {
        const { container } = render(
            <PageAudienceCompareStrip
                compare={COMPARE}
                compareLoading
                bounceRate={0.4}
                bounceRateLoading={false}
                serverLogsMeasured
            />
        )

        expect(container.textContent).not.toContain('610')
        expect(
            container.querySelector('[data-attr="page-audience-compare-agent-requests"]')?.getAttribute('aria-busy')
        ).toEqual('true')
    })
})
