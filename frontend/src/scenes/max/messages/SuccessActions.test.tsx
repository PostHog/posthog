import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { BindLogic, Provider } from 'kea'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { messageRatingsLogic } from 'products/posthog_ai/frontend/api/logics'

import { maxLogic } from '../maxLogic'
import { maxThreadLogic } from '../maxThreadLogic'
import { maxMocks } from '../testUtils'
import { TraceIdProvider } from '../TraceIdContext'
import { QuillSuccessActions } from './quill/QuillSuccessActions'
import { SuccessActions } from './SuccessActions'

jest.mock(
    '@posthog/hogvm',
    () => ({
        exec: jest.fn(),
        execAsync: jest.fn(),
    }),
    { virtual: true }
)

// Both skins share `useAnswerRating`, so the same behavior holds whichever one the flags pick.
describe.each([
    ['lemon', SuccessActions],
    ['quill', QuillSuccessActions],
])('SuccessActions (%s)', (_skin, Actions) => {
    let capture: jest.SpyInstance
    let maxLogicInstance: ReturnType<typeof maxLogic.build>
    let threadLogicInstance: ReturnType<typeof maxThreadLogic.build>

    function ratingEvents(): Record<string, unknown>[] {
        return capture.mock.calls
            .filter(([event, properties]) => event === '$ai_metric' && properties.$ai_metric_name === 'quality')
            .map(([, properties]) => properties)
    }

    beforeEach(() => {
        localStorage.clear()
        useMocks(maxMocks)
        initKeaTests()
        capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)

        maxLogicInstance = maxLogic({ panelId: 'test' })
        maxLogicInstance.mount()
        const threadProps = { panelId: 'test', conversationId: maxLogicInstance.values.frontendConversationId }
        threadLogicInstance = maxThreadLogic(threadProps)
        threadLogicInstance.mount()

        render(
            <Provider>
                <BindLogic logic={maxLogic} props={{ panelId: 'test' }}>
                    <BindLogic logic={maxThreadLogic} props={threadProps}>
                        <TraceIdProvider value="trace-1">
                            <Actions retriable={false} content="The answer" />
                        </TraceIdProvider>
                    </BindLogic>
                </BindLogic>
            </Provider>
        )
    })

    afterEach(() => {
        cleanup()
        threadLogicInstance?.unmount()
        maxLogicInstance?.cache.eventSourceController?.abort()
        maxLogicInstance?.unmount()
        jest.restoreAllMocks()
    })

    it('switches between ratings and removes the active one', () => {
        fireEvent.click(screen.getByLabelText('Good answer'))
        expect(screen.getByLabelText('Remove rating')).toHaveAttribute('aria-pressed', 'true')
        expect(screen.getByLabelText('Bad answer')).toHaveAttribute('aria-pressed', 'false')

        fireEvent.click(screen.getByLabelText('Bad answer'))
        expect(screen.getByLabelText('Good answer')).toHaveAttribute('aria-pressed', 'false')
        expect(screen.getByLabelText('Remove rating')).toHaveAttribute('aria-pressed', 'true')
        expect(screen.getByText('What disappointed you about the answer?')).toBeInTheDocument()

        fireEvent.click(screen.getByLabelText('Remove rating'))
        expect(screen.getByLabelText('Good answer')).toBeInTheDocument()
        expect(screen.getByLabelText('Bad answer')).toHaveAttribute('aria-pressed', 'false')
        expect(screen.queryByText('What disappointed you about the answer?')).not.toBeInTheDocument()
        expect(messageRatingsLogic.values.ratingForKey('trace-1')).toBeNull()

        expect(ratingEvents()).toEqual([
            { $ai_trace_id: 'trace-1', $ai_metric_name: 'quality', $ai_metric_value: 'good', previous_rating: 'none' },
            { $ai_trace_id: 'trace-1', $ai_metric_name: 'quality', $ai_metric_value: 'bad', previous_rating: 'good' },
            { $ai_trace_id: 'trace-1', $ai_metric_name: 'quality', $ai_metric_value: 'none', previous_rating: 'bad' },
        ])
    })

    it('drops an unsent draft and opens an empty form when rated bad again', () => {
        fireEvent.click(screen.getByLabelText('Bad answer'))
        fireEvent.change(screen.getByPlaceholderText('Help us improve PostHog AI…'), {
            target: { value: 'Wrong numbers' },
        })

        fireEvent.click(screen.getByLabelText('Good answer'))
        expect(screen.queryByPlaceholderText('Help us improve PostHog AI…')).not.toBeInTheDocument()

        fireEvent.click(screen.getByLabelText('Bad answer'))
        expect(screen.getByPlaceholderText('Help us improve PostHog AI…')).toHaveValue('')
        expect(capture).not.toHaveBeenCalledWith('$ai_feedback', expect.anything())
    })
})
