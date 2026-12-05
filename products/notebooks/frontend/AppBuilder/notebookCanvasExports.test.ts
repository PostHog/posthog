import type { WidgetStatusApi } from '../generated/api.schemas'
import { canvasExportSources } from './notebookAppLayout'
import { canvasExportOptions } from './notebookCanvasExports'

describe('canvas export options', () => {
    it.each<{ bindings: WidgetStatusApi['input_bindings']; original: string }>([
        { bindings: { records: { source: 'weekly_sales' } }, original: 'original_sales' },
        { bindings: {}, original: 'weekly_sales' },
    ])('keeps logical slots bound to their selected native SQL source: %j', ({ bindings, original }) => {
        const sources = canvasExportSources(
            '<SQLV2 nodeId="weekly" returnVariable="weekly_sales" />\n\n' +
                '<SQLV2 nodeId="extra" returnVariable="additional_sales" />\n\n' +
                '<SQLV2 nodeId="collision" returnVariable="records" />'
        )
        const status = {
            input_contract: [
                { slot: 'records', sourceName: original, schemaHash: '' },
                { slot: 'comparison', sourceName: 'weekly_sales', schemaHash: '' },
                { slot: 'missing', sourceName: 'missing_sales', schemaHash: '' },
            ],
            input_bindings: bindings,
        }
        expect(
            canvasExportOptions(sources, status).map(({ slot, source }) => ({ slot, source_node_id: source.nodeId }))
        ).toEqual([
            { slot: 'records', source_node_id: 'weekly' },
            { slot: 'comparison', source_node_id: 'weekly' },
            { slot: 'additional_sales', source_node_id: 'extra' },
        ])
        expect(canvasExportOptions(sources, null)).toEqual([])
        expect(
            canvasExportOptions(sources, { input_contract: [], input_bindings: {} }).map(({ slot }) => slot)
        ).toEqual(['weekly_sales', 'additional_sales', 'records'])
    })
})
