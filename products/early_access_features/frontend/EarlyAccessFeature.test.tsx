import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { BindLogic, Provider } from 'kea'

import { sceneLayoutLogic } from '~/layout/scenes/sceneLayoutLogic'
import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import {
    AccessControlLevel,
    AccessControlResourceType,
    AppContext,
    EarlyAccessFeatureStage,
    EarlyAccessFeatureType,
} from '~/types'

import { EarlyAccessFeature } from './EarlyAccessFeature'
import { earlyAccessFeatureLogic } from './earlyAccessFeatureLogic'

const SAVED_FEATURE: EarlyAccessFeatureType = {
    id: 'abc-123',
    feature_flag: {
        id: 1,
        team_id: MOCK_TEAM_ID,
        key: 'dark-mode',
        name: '',
        filters: { groups: [] },
        deleted: false,
        active: true,
        ensure_experience_continuity: null,
    },
    name: 'Dark mode',
    description: '',
    stage: EarlyAccessFeatureStage.Draft,
    documentation_url: '',
    created_at: '2024-01-01T00:00:00Z',
    user_access_level: AccessControlLevel.Editor,
}

function renderFeature(id: string): ReturnType<typeof render> {
    return render(
        <Provider>
            <BindLogic logic={earlyAccessFeatureLogic} props={{ id }}>
                <EarlyAccessFeature id={id} />
            </BindLogic>
        </Provider>
    )
}

describe('EarlyAccessFeature', () => {
    const appContext = window.POSTHOG_APP_CONTEXT

    afterEach(() => {
        cleanup()
        window.POSTHOG_APP_CONTEXT = appContext
    })

    it('saves a new feature as a draft with the typed name', async () => {
        const create = recordRequests([201, SAVED_FEATURE])
        useMocks({ post: { '/api/projects/:team_id/early_access_feature/': create.handler } })
        // A new feature has no access level of its own, so the editor reads it from the app context.
        window.POSTHOG_APP_CONTEXT = {
            ...appContext,
            resource_access_control: { [AccessControlResourceType.EarlyAccessFeature]: AccessControlLevel.Editor },
        } as AppContext
        initKeaTests()

        const { container } = renderFeature('new')
        const nameField = await waitFor(() => {
            const field = container.querySelector('[data-attr="scene-title-textarea"]')
            expect(field).toBeTruthy()
            return field as HTMLElement
        })
        fireEvent.change(nameField, { target: { value: 'Dark mode' } })
        fireEvent.blur(nameField)
        await waitFor(() =>
            expect(container.querySelector('[data-attr="save-feature"]')).toHaveTextContent('Save as draft')
        )
        fireEvent.click(container.querySelector('[data-attr="save-feature"]')!)

        await waitFor(() =>
            expect(create.requests).toEqual([
                {
                    method: 'POST',
                    path: `/api/projects/${MOCK_TEAM_ID}/early_access_feature/`,
                    body: expect.objectContaining({ name: 'Dark mode', stage: EarlyAccessFeatureStage.Draft }),
                },
            ])
        )
    })

    it('deletes a saved feature from the scene panel after confirmation', async () => {
        const deletion = recordRequests([204])
        useMocks({
            get: { '/api/projects/:team_id/early_access_feature/:id/': SAVED_FEATURE },
            delete: { '/api/projects/:team_id/early_access_feature/:id/': deletion.handler },
        })
        initKeaTests()
        // ScenePanel portals its actions into the host element the app layout registers.
        const panelHost = document.createElement('div')
        document.body.appendChild(panelHost)
        sceneLayoutLogic.mount()
        sceneLayoutLogic.actions.registerScenePanelElement(panelHost)

        renderFeature(SAVED_FEATURE.id)
        // The panel fills in behind a one second timer.
        await waitFor(() => expect(document.querySelector('[data-attr="early-access-feature-delete"]')).toBeTruthy(), {
            timeout: 5000,
        })
        fireEvent.click(document.querySelector('[data-attr="early-access-feature-delete"]')!)
        expect(await screen.findByText('Permanently delete feature?')).toBeInTheDocument()
        fireEvent.click(document.querySelector('[data-attr="confirm-delete-feature"]')!)

        await waitFor(() =>
            expect(deletion.requests).toEqual([
                {
                    method: 'DELETE',
                    path: `/api/projects/${MOCK_TEAM_ID}/early_access_feature/${SAVED_FEATURE.id}/`,
                    body: null,
                },
            ])
        )
    })
})
