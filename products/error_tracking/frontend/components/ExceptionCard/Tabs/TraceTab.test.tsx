import '@testing-library/jest-dom'

import { render, waitFor } from '@testing-library/react'
import { BindLogic } from 'kea'

import { initKeaTests } from '~/test/init'

import { exceptionCardLogic } from '../exceptionCardLogic'
import { TraceTab } from './TraceTab'

jest.mock('products/tracing/frontend/components/TraceEmbed/TraceEmbed', () => ({
    TraceEmbed: () => <div data-attr="trace-embed" />,
}))

jest.mock('lib/ui/quill', () => ({
    TabsContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

describe('TraceTab', () => {
    beforeEach(() => {
        initKeaTests()
    })

    test.each([
        ['unsampled', false, 'error-tracking-trace-tab-not-sampled', 'trace-embed'],
        ['sampled', true, 'trace-embed', 'error-tracking-trace-tab-not-sampled'],
        ['unknown sampling', undefined, 'trace-embed', 'error-tracking-trace-tab-not-sampled'],
    ])('a %s trace shows only its own view', async (_name, traceSampled, shown, hidden) => {
        const { container } = render(
            <BindLogic logic={exceptionCardLogic} props={{ issueId: 'issue-id', loading: false }}>
                <TraceTab traceId="trace-id" spanId={null} traceSampled={traceSampled} />
            </BindLogic>
        )

        await waitFor(() => expect(container.querySelector(`[data-attr="${shown}"]`)).not.toBeNull())
        expect(container.querySelector(`[data-attr="${hidden}"]`)).toBeNull()
    })
})
