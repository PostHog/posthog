import { cleanup, fireEvent, render, within } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { ContentAutopilotCitationsTable } from './ContentAutopilotCitationsTable'
import { EXAMPLE_PROMPT_CITATIONS } from './contentAutopilotStoryFixtures'
import { DATAFORSEO_ANSWERS_NOTE } from './utils'

describe('ContentAutopilotCitationsTable', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it.each([
        ['chatgpt-app', true],
        ['claude-web-search', false],
    ])('an expanded %s answer shows the third-party note: %s', (engine, shown) => {
        const citation = { ...EXAMPLE_PROMPT_CITATIONS[0], engine, answer_snippet: 'Example records sessions.' }
        const { container } = render(
            <ContentAutopilotCitationsTable
                citations={[citation]}
                loading={false}
                fullAnswers={{}}
                onOpenPrompt={jest.fn()}
                onExpand={jest.fn()}
            />
        )

        fireEvent.click(within(container).getByLabelText('Expand row'))

        expect(within(container).queryByText(DATAFORSEO_ANSWERS_NOTE) !== null).toBe(shown)
    })
})
