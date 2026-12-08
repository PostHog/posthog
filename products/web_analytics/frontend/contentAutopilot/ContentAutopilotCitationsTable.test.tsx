import { cleanup, fireEvent, render, within } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import { ContentAutopilotCitationsTable } from './ContentAutopilotCitationsTable'
import { EXAMPLE_PROMPT_CITATIONS } from './contentAutopilotStoryFixtures'

describe('ContentAutopilotCitationsTable', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    const NOTICE =
        'This engine sends the full text of each checked prompt to a third-party data provider, which answers it.'

    it.each([
        ['an engine the frontend has never heard of', 'new-provider-engine', NOTICE],
        ['an engine without a notice', 'claude-web-search', null],
    ])('an expanded answer from %s shows the notice the API sent', (_name, engine, notice) => {
        const citation = {
            ...EXAMPLE_PROMPT_CITATIONS[0],
            engine,
            notice,
            answer_snippet: 'Example records sessions.',
        }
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

        expect(within(container).queryByText(NOTICE) !== null).toBe(notice !== null)
    })
})
