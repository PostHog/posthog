import { MOCK_DEFAULT_PROJECT, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { projectLogic } from 'scenes/projectLogic'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ProjectDangerZone } from './ProjectDangerZone'

describe('ProjectDangerZone', () => {
    afterEach(() => {
        cleanup()
    })

    it('keeps delete disabled until the exact project name is typed, then deletes the project', async () => {
        const deletion = recordRequests([204])
        useMocks({ delete: { '/api/projects/:id': deletion.handler } })
        initKeaTests()
        projectLogic.mount()
        await expectLogic(projectLogic).toMatchValues({ currentProject: MOCK_DEFAULT_PROJECT })

        const { container } = render(
            <Provider>
                <ProjectDangerZone />
            </Provider>
        )
        fireEvent.click(container.querySelector('[data-attr="delete-project-button"]')!)
        const confirmButton = document.querySelector('[data-attr="delete-project-ok"]')!
        const nameInput = document.querySelector('.LemonModal input')!
        expect(confirmButton).toHaveAttribute('aria-disabled', 'true')

        fireEvent.change(nameInput, { target: { value: 'wrong-name' } })
        expect(confirmButton).toHaveAttribute('aria-disabled', 'true')
        fireEvent.click(confirmButton)

        fireEvent.change(nameInput, { target: { value: MOCK_DEFAULT_PROJECT.name } })
        expect(confirmButton).toHaveAttribute('aria-disabled', 'false')
        fireEvent.click(confirmButton)

        // A click on the disabled button would have recorded a second DELETE.
        await waitFor(() =>
            expect(deletion.requests).toEqual([
                { method: 'DELETE', path: `/api/projects/${MOCK_TEAM_ID}/`, body: null },
            ])
        )
    })
})
