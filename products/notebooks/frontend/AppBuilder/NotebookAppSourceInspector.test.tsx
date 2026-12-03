import { act, cleanup, render, screen, waitFor } from '@testing-library/react'

import { initKeaTests } from '~/test/init'

import * as notebookApi from '../generated/api'
import type { NotebookAppReleaseApi } from '../generated/api.schemas'
import { emptyAppLayout, newAppBlock } from './notebookAppLayout'
import { NotebookAppViewerSourceInspector } from './NotebookAppSourceInspector'
import { notebookAppViewerLogic } from './notebookAppViewerLogic'

describe('app session source inspection', () => {
    beforeEach(() => initKeaTests())
    afterEach(() => {
        cleanup()
        jest.restoreAllMocks()
    })

    it('inspects preview inputs and keeps private results stale after native refresh', async () => {
        jest.spyOn(notebookApi, 'notebooksAppDraftQueriesCreate').mockResolvedValue([])
        jest.spyOn(notebookApi, 'notebooksAppDraftComputeCreate').mockResolvedValue({ text: '42' })
        const draft: NotebookAppReleaseApi = {
            revision: 1,
            title: 'Preview',
            markdown: '<PythonV2 nodeId="analysis" code="print(region)" />',
            variables: [{ name: 'region', type: 'string', value: 'us' }],
            layout: {
                ...emptyAppLayout(),
                blocks: [
                    newAppBlock('cell', 'overview', { node_id: 'analysis' }),
                    newAppBlock('input', 'overview', { variable: 'region' }),
                ],
            },
            published_at: null,
            results_as_of: null,
            has_previous: false,
        }
        const viewer = { project: '1', shortId: 'inspect-preview', sessionId: 'preview', draft }
        const logic = notebookAppViewerLogic(viewer)
        const unmount = logic.mount()
        try {
            await waitFor(() => expect(logic.values.release).toEqual(draft))
            act(() => logic.actions.setAuto(false))
            act(() => logic.actions.changeInput('region', 'eu'))
            render(<NotebookAppViewerSourceInspector viewer={viewer} onClose={() => {}} onSource={() => {}} />)
            expect(screen.getByText('"eu"')).toBeTruthy()
            expect(screen.queryByText('"us"')).toBeNull()
            act(() => logic.actions.runPrivateCell('analysis', 'python'))
            await waitFor(() => expect(screen.getByText('Run privately in this session')).toBeTruthy())
            act(() => logic.actions.changeInput('region', 'apac'))
            await act(async () => {
                await logic.asyncActions.refresh()
            })
            expect(logic.values.dirty).toBe(false)
            expect(screen.getByText('Stale: inputs changed since this private run')).toBeTruthy()
            expect(screen.getByText('"apac"')).toBeTruthy()
        } finally {
            unmount()
        }
    })
})
