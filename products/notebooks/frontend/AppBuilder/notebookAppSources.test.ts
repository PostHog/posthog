import { emptyAppLayout, newAppBlock } from './notebookAppLayout'
import { notebookAppSources } from './notebookAppSources'

describe('notebook app sources', () => {
    it('resolves exported aliases to their source and transitive notebook dependencies', () => {
        const markdown = [
            '<SQLV2 nodeId="raw" returnVariable="raw_rows" code="select 1 as value" />',
            '<SQLV2 nodeId="filtered" returnVariable="filtered_rows" code="select * from raw_rows" />',
            '<PythonV2 nodeId="total" returnVariable="total_rows" code="total_rows = filtered_rows.sum()" />',
            '<SQLV2 nodeId="unrelated" returnVariable="other_rows" code="select 2" />',
        ].join('\n\n')
        const sources = notebookAppSources(markdown, {
            ...emptyAppLayout(),
            blocks: [
                newAppBlock('widget', 'overview', {
                    node_id: 'app-widget-main',
                    canvas_exports: [
                        { slot: 'summary', source_node_id: 'total' },
                        { slot: 'headline', source_node_id: 'total' },
                    ],
                }),
            ],
        })
        expect(sources).toHaveLength(1)
        expect(sources[0]).toMatchObject({ nodeId: 'total', slots: ['summary', 'headline'], cell: { id: 'total' } })
        expect(sources[0].calculation?.code).toBe('total_rows = filtered_rows.sum()')
        expect(sources[0].upstream.map((node) => node.nodeId)).toEqual(['raw', 'filtered'])
    })

    it('keeps missing bindings visible while ignoring text and inputs without sources', () => {
        const sources = notebookAppSources('', {
            ...emptyAppLayout(),
            blocks: [
                newAppBlock('cell', 'overview', { node_id: 'deleted' }),
                newAppBlock('input', 'overview', { variable: 'region' }),
                newAppBlock('text', 'overview', { text: 'Context' }),
            ],
        })
        expect(sources).toEqual([
            { nodeId: 'deleted', slots: [], cell: undefined, calculation: undefined, upstream: [] },
        ])
    })
})
