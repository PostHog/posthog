import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { BindLogic } from 'kea'

import { notebookTestTemplate } from 'scenes/notebooks/Notebook/__mocks__/notebook-template-for-snapshot'
import { buildMarkdownNotebookContent } from 'scenes/notebooks/Notebook/markdownNotebookV2'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { appSourceCells } from './notebookAppLayout'
import { NotebookCanvasSettings } from './NotebookCanvasSettings'

describe('NotebookCanvasSettings', () => {
    it('reselects the logical slot without granting other slots backed by the same dataframe', async () => {
        initKeaTests()
        const markdown = '<SQLV2 nodeId="weekly" returnVariable="weekly_sales" />\n\n<Widget nodeId="view" />'
        const saved = {
            ...notebookTestTemplate('Canvas', []),
            short_id: 'canvas-test',
            content: buildMarkdownNotebookContent(markdown),
        }
        useMocks({
            get: {
                '/api/projects/:team_id/notebooks/canvas-test': () => [200, saved],
                '/api/projects/:team_id/notebooks/canvas-test/collab/stream': () => [503, {}],
                '/api/projects/:team_id/notebooks/canvas-test/widgets/view/status': () => [
                    200,
                    {
                        input_contract: [
                            { slot: 'records', sourceName: 'original', schemaHash: '' },
                            { slot: 'comparison', sourceName: 'weekly_sales', schemaHash: '' },
                        ],
                        input_bindings: { records: { source: 'weekly_sales' } },
                    },
                ],
            },
        })
        let layout: NotebookAppLayoutApi = {
            tabs: [{ id: 'main', title: 'Main' }],
            blocks: [
                {
                    id: 'canvas',
                    kind: 'cell',
                    node_id: 'view',
                    tab_id: 'main',
                    canvas_exports: [{ slot: 'records', source_node_id: 'weekly' }],
                },
            ],
        }
        const onChange = (next: NotebookAppLayoutApi): void => {
            layout = next
        }
        const settings = (): JSX.Element => (
            <BindLogic logic={notebookLogic} props={{ shortId: saved.short_id }}>
                <NotebookCanvasSettings
                    layout={layout}
                    cells={appSourceCells(markdown)}
                    markdown={markdown}
                    variables={[]}
                    onChange={onChange}
                    onSource={jest.fn()}
                />
            </BindLogic>
        )
        const { rerender } = render(settings())
        const records = await screen.findByLabelText<HTMLInputElement>('records')
        await waitFor(() => expect(records.disabled).toBe(false))
        fireEvent.click(records)
        expect(layout.blocks[0].canvas_exports).toEqual([])
        rerender(settings())
        fireEvent.click(screen.getByLabelText('records'))
        expect(layout.blocks[0].canvas_exports).toEqual([{ slot: 'records', source_node_id: 'weekly' }])
        expect(screen.getByLabelText<HTMLInputElement>('comparison').checked).toBe(false)
    })
})
