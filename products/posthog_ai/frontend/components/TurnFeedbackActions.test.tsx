import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import posthog from 'posthog-js'

import { initKeaTests } from '~/test/init'

import { messageRatingsLogic } from '../logics/messageRatingsLogic'
import { TurnFeedbackActions } from './TurnFeedbackActions'

describe('TurnFeedbackActions', () => {
    let capture: jest.SpyInstance

    function button(rating: 'good' | 'bad'): HTMLElement {
        return document.querySelector(`[data-attr="posthog-ai-turn-rating-${rating}"]`) as HTMLElement
    }

    function ratingEvents(): [string, string][] {
        return capture.mock.calls
            .filter(([event, properties]) => event === '$ai_metric' && properties.$ai_metric_name === 'quality')
            .map(([, properties]) => [properties.$ai_metric_value, properties.previous_rating])
    }

    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
        capture = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
        render(
            <TurnFeedbackActions
                sessionId="task-1"
                turnIndex={0}
                run={{ taskId: 'task-1', runId: 'run-1' }}
                traceId="trace-1"
                turnText="The answer"
            />
        )
    })

    afterEach(() => {
        cleanup()
        capture.mockRestore()
    })

    it('switches between ratings and removes the active one', () => {
        fireEvent.click(button('good'))
        expect(button('bad')).toBeInTheDocument()
        expect(button('good')).toHaveAttribute('aria-pressed', 'true')
        expect(button('good')).toHaveAttribute('aria-label', 'Remove rating')

        fireEvent.click(button('bad'))
        expect(button('good')).toHaveAttribute('aria-pressed', 'false')
        expect(button('bad')).toHaveAttribute('aria-pressed', 'true')
        expect(screen.getByText('What disappointed you about the answer?')).toBeInTheDocument()

        fireEvent.click(button('bad'))
        expect(button('bad')).toHaveAttribute('aria-pressed', 'false')
        expect(button('good')).toHaveAttribute('aria-label', 'Good answer')
        expect(screen.queryByText('What disappointed you about the answer?')).not.toBeInTheDocument()
        expect(messageRatingsLogic.values.ratingForKey('trace-1')).toBeNull()

        expect(ratingEvents()).toEqual([
            ['good', 'none'],
            ['bad', 'good'],
            ['none', 'bad'],
        ])
    })

    it('drops an unsent draft and opens an empty form when rated bad again', () => {
        fireEvent.click(button('bad'))
        fireEvent.change(screen.getByPlaceholderText('Help us improve PostHog AI…'), {
            target: { value: 'Wrong numbers' },
        })

        fireEvent.click(button('good'))
        expect(screen.queryByPlaceholderText('Help us improve PostHog AI…')).not.toBeInTheDocument()

        fireEvent.click(button('bad'))
        expect(screen.getByPlaceholderText('Help us improve PostHog AI…')).toHaveValue('')
        expect(capture).not.toHaveBeenCalledWith('$ai_feedback', expect.anything())
    })

    it('closes the thank-you message when a submitted bad rating is removed', () => {
        fireEvent.click(button('bad'))
        fireEvent.change(screen.getByPlaceholderText('Help us improve PostHog AI…'), {
            target: { value: 'Wrong numbers' },
        })
        fireEvent.click(document.querySelector('[data-attr="posthog-ai-turn-feedback-submit"]') as HTMLElement)
        expect(screen.getByText('Thank you for your feedback!')).toBeInTheDocument()

        fireEvent.click(button('bad'))
        expect(screen.queryByText('Thank you for your feedback!')).not.toBeInTheDocument()
        expect(capture).toHaveBeenCalledWith(
            '$ai_feedback',
            expect.objectContaining({ $ai_feedback_text: 'Wrong numbers' })
        )
    })
})
