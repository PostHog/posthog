import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { WorkflowTagsCell } from './WorkflowTagsCell'

describe('WorkflowTagsCell', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/tags/': { results: [], next: null },
                '/api/environments/:team_id/tags/': { results: [], next: null },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it.each<[string, () => void, string]>([
        ['hidden tags', () => fireEvent.click(screen.getByLabelText('Show 2 more tags')), 'echo'],
        [
            'tag editor',
            () => {
                fireEvent.click(screen.getByLabelText('Edit tags'))
                fireEvent.focus(document.querySelector('input') as HTMLInputElement)
            },
            'Add "echo"',
        ],
    ])('keeps the popover of the %s out of session replay', async (_, openPopover, shownTag) => {
        render(
            <Provider>
                <WorkflowTagsCell
                    tags={['alpha', 'bravo', 'charlie', 'delta', 'echo']}
                    canEdit
                    onChange={() => {}}
                    onTagClick={() => {}}
                />
            </Provider>
        )

        openPopover()

        const popover = (await screen.findAllByText(shownTag))
            .map((tag) => tag.closest('.Popover'))
            .find((found) => found !== null)
        expect(popover).toHaveClass('ph-no-capture')
    })
})
