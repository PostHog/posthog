import '@testing-library/jest-dom'

import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'
import { useState } from 'react'

import { initKeaTests } from '~/test/init'

import { TagSelect } from './TagSelect'

// `getByLabelText` walks every label on each `waitFor` poll, which takes seconds over a full page of tags.
const tagOption = (label: string): HTMLElement | null => document.querySelector(`[aria-label="${label}"]`)

describe('TagSelect', () => {
    beforeEach(() => initKeaTests())
    afterEach(() => cleanup())

    it('searches only the supplied tags and keeps multi-selection when the search changes', async () => {
        const onChange = jest.fn()
        const options = [
            { tag: 'revenue', count: 1 },
            ...Array.from({ length: 150 }, (_, index) => ({ tag: `topic-${index + 1}`, count: 150 - index })),
        ]
        render(
            <Provider>
                <TagSelect defaultLabel="Any tag" options={options} value={['revenue']} onChange={onChange} />
            </Provider>
        )

        await userEvent.click(screen.getByText('revenue'))
        await waitFor(() => expect(tagOption('topic-1 (150)')).not.toBeNull())
        expect(screen.getByText('Clear selection')).toBeInTheDocument()
        expect(tagOption('topic-150 (1)')).toBeNull()
        await userEvent.type(screen.getByPlaceholderText('Search tags'), 'topic-150')
        await waitFor(() => expect(tagOption('topic-150 (1)')).not.toBeNull())
        expect(tagOption('revenue (1)')).toBeNull()
        expect(screen.queryByText('Clear selection')).not.toBeInTheDocument()
        await userEvent.click(tagOption('topic-150 (1)')!)
        expect(onChange).toHaveBeenCalledWith(['revenue', 'topic-150'])
    })

    it('shows a retry when a tag page fails to load', async () => {
        const loadTags = jest
            .fn()
            .mockRejectedValueOnce(new Error('Request failed'))
            .mockResolvedValue({
                results: [
                    { tag: 'available', count: 2, is_verified: true },
                    { tag: 'ordinary', count: 1, is_verified: false },
                ],
                hasMore: false,
            })

        function ControlledTagSelect(): JSX.Element {
            const [value, setValue] = useState<string[]>([])
            return <TagSelect value={value} onChange={setValue} loadTags={loadTags} />
        }

        render(
            <Provider>
                <ControlledTagSelect />
            </Provider>
        )

        await userEvent.click(screen.getByText('Any tags'))
        await userEvent.click(
            await screen.findByText("Couldn't load tags. Try again.", { selector: '.LemonButton__content' })
        )
        const verified = await screen.findByLabelText('available (2). Verified tag')
        expect(screen.getByLabelText('ordinary (1)')).toHaveAttribute('role', 'checkbox')
        expect(screen.queryByText('Clear selection')).not.toBeInTheDocument()
        await userEvent.click(verified)
        expect(screen.getByLabelText('available (2). Verified tag')).toHaveAttribute('aria-checked', 'true')
        expect(loadTags).toHaveBeenCalledTimes(2)
    })

    it('ignores a page that finishes after the picker closes', async () => {
        let resolveFirstPage: (page: { results: { tag: string }[]; hasMore: boolean }) => void = () => {}
        let resolveNextPage: (page: { results: { tag: string }[]; hasMore: boolean }) => void = () => {}
        const loadTags = jest
            .fn()
            .mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        resolveFirstPage = resolve
                    })
            )
            .mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        resolveNextPage = resolve
                    })
            )
        render(
            <Provider>
                <TagSelect value={['selected']} onChange={jest.fn()} loadTags={loadTags} />
            </Provider>
        )

        await userEvent.click(screen.getAllByText('selected')[0].closest('button')!)
        await waitFor(() => expect(loadTags).toHaveBeenCalledTimes(1))
        await userEvent.click(screen.getByText('Clear selection'))
        expect(screen.getAllByText('selected')[0].closest('button')!).toHaveFocus()
        await act(async () => {
            resolveFirstPage({ results: [{ tag: 'stale' }], hasMore: false })
        })
        await userEvent.click(screen.getAllByText('selected')[0].closest('button')!)
        await waitFor(() => expect(loadTags).toHaveBeenCalledTimes(2))
        expect(screen.queryByLabelText('stale')).not.toBeInTheDocument()
        await act(async () => {
            resolveNextPage({ results: [{ tag: 'current' }], hasMore: false })
        })
        expect(screen.getByLabelText('current')).toBeInTheDocument()
        expect(screen.getByLabelText('selected')).toHaveAttribute('aria-checked', 'true')
    })
})
