import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonTable } from '@posthog/lemon-ui'

import type { NotebookComponentBlockNode } from 'lib/components/MarkdownNotebook/types'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { objectsEqual } from 'lib/utils/objects'

import type { NotebookAppComputeResultApi } from '../generated/api.schemas'
import { notebookAppViewerLogic, type ViewerProps } from './notebookAppViewerLogic'
import { QuillViewerComputeControls } from './QuillViewerComputeControls'

type ViewerComputeKind = 'python' | 'connected_sql' | 'dataframe_sql'

function getViewerComputeKind(cell: NotebookComponentBlockNode): ViewerComputeKind {
    if (cell.tagName === 'PythonV2') {
        return 'python'
    }
    return cell.props.connectionId ? 'connected_sql' : 'dataframe_sql'
}

function getViewerComputeHint(kind: ViewerComputeKind, inputsChanged: boolean): string {
    if (inputsChanged) {
        return 'Inputs changed. Run again to update this result.'
    }
    return kind !== 'connected_sql'
        ? 'Runs in a private sandbox with your current inputs.'
        : 'Uses your access to the connected data source.'
}

export function ViewerComputeControls({
    viewer,
    cell,
}: {
    viewer: ViewerProps
    cell: NotebookComponentBlockNode
}): JSX.Element | null {
    const { privateCells, variables, nativeOutputIds } = useValues(notebookAppViewerLogic(viewer))
    const { runPrivateCell } = useActions(notebookAppViewerLogic(viewer))
    const quillSurface = useQuillSurface()
    if (
        cell.tagName === 'SQLV2' &&
        !cell.props.connectionId &&
        (!nativeOutputIds || nativeOutputIds.includes(cell.id))
    ) {
        return null
    }
    const { result, loading, error } = privateCells[cell.id] ?? {}
    const kind = getViewerComputeKind(cell)
    const runLabel = kind === 'python' ? 'Run Python for me' : 'Run query for me'
    const hint = getViewerComputeHint(kind, !!result && !objectsEqual(variables, result.inputs))
    if (quillSurface) {
        return (
            <QuillViewerComputeControls
                runLabel={runLabel}
                hint={hint}
                loading={!!loading}
                error={error}
                onRun={() => runPrivateCell(cell.id, kind)}
            />
        )
    }
    return (
        <div>
            <div className="flex flex-wrap gap-2 items-center mb-2">
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => runPrivateCell(cell.id, kind)}
                    loading={loading}
                >
                    {runLabel}
                </LemonButton>
                <span className="text-secondary">{hint}</span>
            </div>
            {error && <LemonBanner type="error">{error}</LemonBanner>}
        </div>
    )
}

export function ViewerComputeResult({ data }: { data: NotebookAppComputeResultApi }): JSX.Element {
    return data.rows && data.columns ? (
        <LemonTable
            dataSource={data.rows}
            pagination={{ pageSize: 20 }}
            virtualizedColumnWidth={160}
            columns={data.columns.map((title, index) => ({
                title,
                key: String(index),
                render: (_, row) => String(row[index] ?? ''),
            }))}
        />
    ) : (
        <pre className="whitespace-pre-wrap">{data.text || 'Calculation finished.'}</pre>
    )
}
