import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AnnotationScope } from '~/types'

import { AnnotationModal, NewAnnotationButton } from './AnnotationModal'

describe('AnnotationModal', () => {
    afterEach(() => {
        cleanup()
    })

    it('posts the typed annotation to the annotations endpoint', async () => {
        const create = recordRequests([201, { id: 1, content: 'Launch day', scope: AnnotationScope.Project }])
        useMocks({ post: { '/api/projects/:team_id/annotations/': create.handler } })
        initKeaTests()

        const { container } = render(
            <Provider>
                <NewAnnotationButton />
                <AnnotationModal />
            </Provider>
        )
        fireEvent.click(container.querySelector('[data-attr="create-annotation"]')!)
        fireEvent.change(document.querySelector('textarea[data-attr="create-annotation-input"]')!, {
            target: { value: 'Launch day' },
        })
        fireEvent.click(document.querySelector('[data-attr="create-annotation-submit"]')!)

        await waitFor(() =>
            expect(create.requests).toEqual([
                {
                    method: 'POST',
                    path: `/api/projects/${MOCK_TEAM_ID}/annotations/`,
                    body: {
                        date_marker: expect.any(String),
                        content: 'Launch day',
                        emoji: null,
                        scope: AnnotationScope.Project,
                        dashboard_item: null,
                        dashboard_id: null,
                    },
                },
            ])
        )
    })
})
