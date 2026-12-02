import { NodeKind } from '~/queries/schema/schema-general'

import { buildAnalysisTemplate, type AnalysisTemplateKind } from './analysisTemplates'
import { appSourceCells, emptyAppLayout, newAppBlock } from './notebookAppLayout'

describe('analysis templates', () => {
    it.each<AnalysisTemplateKind>(['activation', 'retention', 'funnel', 'experiment'])(
        'adds %s sources without replacing existing notebook content or cards',
        (kind) => {
            const markdown = '<SQLV2 nodeId="existing" code="select 1" />'
            const layout = { ...emptyAppLayout(), blocks: [newAppBlock('cell', 'overview', { node_id: 'existing' })] }
            const result = buildAnalysisTemplate(
                markdown,
                layout,
                kind === 'experiment'
                    ? { kind, experimentId: 42 }
                    : { kind, entryEvent: 'account_created', outcomeEvent: 'report_saved' }
            )
            expect(result.markdown.startsWith(markdown)).toBe(true)
            expect(result.layout.blocks[0]).toEqual(layout.blocks[0])
            expect(result.layout.tabs).toHaveLength(2)
            const added = appSourceCells(result.markdown).filter((cell) => cell.id !== 'existing')
            expect(new Set(added.map((cell) => cell.id)).size).toBe(added.length)
            expect(result.layout.blocks.slice(1).every((block) => block.tab_id === result.tabId)).toBe(true)
            const query = added.find((cell) => cell.type === 'component' && cell.tagName === 'Query')
            const recording = added.find((cell) => cell.type === 'component' && cell.tagName === 'RecordingPlaylist')
            const expectedSource =
                kind === 'experiment'
                    ? { tagName: 'Experiment', props: { id: 42 } }
                    : {
                          props: {
                              query: {
                                  source:
                                      kind === 'retention'
                                          ? {
                                                kind: NodeKind.RetentionQuery,
                                                retentionFilter: {
                                                    targetEntity: { id: 'account_created' },
                                                    returningEntity: { id: 'report_saved' },
                                                    retentionType: 'retention_first_time',
                                                },
                                            }
                                          : {
                                                kind: NodeKind.FunnelsQuery,
                                                series: [{ event: 'account_created' }, { event: 'report_saved' }],
                                            },
                              },
                          },
                      }
            expect(kind === 'experiment' ? added[0] : query).toMatchObject(expectedSource)
            expect(recording).toMatchObject({
                props: {
                    universalFilters:
                        kind === 'experiment'
                            ? { experiment_exposure: { experiment_id: 42 } }
                            : { filter_group: { values: [{ values: [{ type: 'events', id: 'account_created' }] }] } },
                },
            })
        }
    )

    it('rejects adding a template to a canvas without changing its layout', () => {
        const layout = {
            ...emptyAppLayout(),
            blocks: [newAppBlock('widget', 'overview', { node_id: 'app-widget-main', canvas_exports: [] })],
        }
        expect(() => buildAnalysisTemplate('', layout, { kind: 'experiment', experimentId: 42 })).toThrow(
            'Switch to a grid'
        )
        expect(layout.blocks).toHaveLength(1)
    })
})
