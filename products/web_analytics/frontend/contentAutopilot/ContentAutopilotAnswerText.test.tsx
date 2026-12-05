import { cleanup, render } from '@testing-library/react'

import { ContentAutopilotAnswerText } from './ContentAutopilotAnswerText'

describe('ContentAutopilotAnswerText', () => {
    afterEach(() => {
        cleanup()
    })

    it.each([
        ['google-ai-overview', 'Google showed no AI Overview for this search.'],
        ['claude-web-search', 'The engine returned an empty answer.'],
    ])('an empty %s answer reads "%s"', (engine, copy) => {
        const { container } = render(
            <ContentAutopilotAnswerText engine={engine} text="" mentions={null} sentences={[]} />
        )

        expect(container.textContent).toBe(copy)
    })
})
