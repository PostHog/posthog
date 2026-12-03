import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'

import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { NotebookApi } from '../generated/api.schemas'
import { notebookAppCreationLogic } from './notebookAppCreationLogic'

describe('app template creation', () => {
    beforeEach(() => initKeaTests())

    it('saves the chosen analysis and its sources together before opening the builder', async () => {
        const requests: NotebookApi[] = []
        useMocks({
            post: {
                '/api/projects/:projectId/notebooks/': async ({ request }) => {
                    const body = (await request.json()) as NotebookApi
                    requests.push(body)
                    return [200, { ...body, short_id: 'analysis-app' }]
                },
            },
        })
        const logic = notebookAppCreationLogic()
        const unmount = logic.mount()
        try {
            logic.actions.showTemplateModal()
            expect(requests).toEqual([])
            await logic.asyncActions.createApp({ kind: 'experiment', experimentId: 42 })
            await waitFor(() => expect(logic.values.templateModalOpen).toBe(false))
            expect(logic.values.error).toBeNull()
            expect(requests).toHaveLength(1)
            expect(requests[0].app_draft).toMatchObject({ presentation: 'grid', title: 'Experiment follow-up' })
            expect(JSON.stringify(requests[0].content)).toContain('Experiment')
            expect(JSON.stringify(requests[0].content)).toContain('42')
            expect(router.values.location.pathname.endsWith(urls.notebook('analysis-app'))).toBe(true)
            expect(router.values.searchParams).toEqual({ view: 'builder' })
        } finally {
            unmount()
        }
    })

    it('keeps the chooser open and creates no notebook when the analysis sources are invalid', async () => {
        const requests: unknown[] = []
        useMocks({
            post: {
                '/api/projects/:projectId/notebooks/': async ({ request }) => {
                    requests.push(await request.json())
                    return [500, {}]
                },
            },
        })
        const logic = notebookAppCreationLogic()
        const unmount = logic.mount()
        try {
            logic.actions.showTemplateModal()
            await logic.asyncActions.createApp({ kind: 'experiment', experimentId: 0 })
            expect(logic.values.error).toBeTruthy()
            expect(logic.values.templateModalOpen).toBe(true)
            expect(logic.values.createdNotebook).toBeNull()
            expect(requests).toEqual([])
        } finally {
            unmount()
        }
    })
})
