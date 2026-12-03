import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useMemo, useState } from 'react'

import { LemonBanner, LemonButton, LemonModal, LemonSelect, LemonTable } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { CodeEditorResizeable } from 'lib/monaco/CodeEditorResizable'
import type { NotebookStaleReason } from 'scenes/notebooks/Notebook/notebookNodeStalenessLogic'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { appCellTitle } from './notebookAppLayout'
import { notebookAppSources, sourceResultStatus } from './notebookAppSources'
import {
    notebookAppViewerLogic,
    type PrivateCellState,
    type ViewerOutput,
    type ViewerProps,
} from './notebookAppViewerLogic'

export function NotebookAppSourceInspector({
    shortId,
    markdown,
    layout,
    variables,
    outputs = {},
    privateCells = {},
    staleNodeIds = {},
    updatedAt,
    resultsAsOf,
    busy = false,
    dirty = false,
    onSource,
    onClose,
}: {
    shortId: string
    markdown: string
    layout: NotebookAppLayoutApi
    variables: NotebookVariable[]
    outputs?: Record<string, ViewerOutput>
    privateCells?: Record<string, PrivateCellState>
    staleNodeIds?: Record<string, NotebookStaleReason>
    updatedAt?: string
    resultsAsOf?: string | null
    busy?: boolean
    dirty?: boolean
    onSource: (nodeId: string) => void
    onClose: () => void
}): JSX.Element {
    const sources = useMemo(() => notebookAppSources(markdown, layout), [markdown, layout])
    const [selectedId, setSelectedId] = useState(sources[0]?.nodeId)
    const selected = sources.find((source) => source.nodeId === selectedId) ?? sources[0]
    const cell = selected?.cell
    const output = selected && outputs[selected.nodeId]
    const privateCell = selected && privateCells[selected.nodeId]
    const code = output?.query ?? selected?.calculation?.code
    return (
        <LemonModal
            title="App data sources"
            onClose={onClose}
            width={800}
            footer={<LemonButton onClick={onClose}>Close</LemonButton>}
        >
            <div className="flex flex-col gap-4 min-w-0 ph-no-capture">
                <p className="m-0 text-secondary">
                    Inspect the data supplied to this app. Calculations inside generated React code are available in
                    View app source.
                </p>
                {dirty && (
                    <LemonBanner type="warning">Current inputs have not been applied to all results.</LemonBanner>
                )}
                {busy && <div role="status">Updating app results…</div>}
                {updatedAt ? (
                    <div>
                        <span>SQL results refreshed </span>
                        <TZLabel time={updatedAt} />
                    </div>
                ) : resultsAsOf ? (
                    <div>
                        <span>Oldest published result </span>
                        <TZLabel time={resultsAsOf} />
                    </div>
                ) : (
                    <span className="text-secondary">No result timestamp is available.</span>
                )}
                {!sources.length ? (
                    <LemonBanner type="info">
                        This app has no data sources. Add a notebook cell or export a dataframe in App data and
                        controls.
                    </LemonBanner>
                ) : (
                    <>
                        <LemonSelect
                            fullWidth
                            aria-label="App data source"
                            value={selected?.nodeId}
                            options={sources.map((source) => ({
                                value: source.nodeId,
                                label:
                                    source.slots.join(', ') ||
                                    (source.cell ? appCellTitle(source.cell) : 'Missing source'),
                            }))}
                            onChange={(nodeId) => {
                                setSelectedId(nodeId)
                                posthog.capture('notebook app source inspected', { short_id: shortId })
                            }}
                        />
                        {!selected || !cell ? (
                            <LemonBanner type="warning">
                                This source is missing from this version of the notebook. Ask an editor to update the
                                app's data sources.
                            </LemonBanner>
                        ) : (
                            <>
                                <div className="flex flex-wrap items-center justify-between gap-2">
                                    <strong className="break-words">{appCellTitle(cell)}</strong>
                                    <LemonButton size="small" onClick={() => onSource(cell.id)}>
                                        Open source cell
                                    </LemonButton>
                                </div>
                                <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2">
                                    <dt>Dataframe</dt>
                                    <dd className="m-0 break-all">
                                        {selected.calculation?.exports.join(', ') || 'No dataframe export'}
                                    </dd>
                                    <dt>Result</dt>
                                    <dd className="m-0">
                                        {sourceResultStatus(
                                            cell,
                                            variables,
                                            output,
                                            privateCell,
                                            !!staleNodeIds[cell.id]
                                        )}
                                    </dd>
                                    {!privateCell?.result &&
                                        cell.type === 'component' &&
                                        typeof cell.props.runId === 'string' && (
                                            <>
                                                <dt>Saved run</dt>
                                                <dd className="m-0 break-all">{cell.props.runId}</dd>
                                            </>
                                        )}
                                </dl>
                                {code && (
                                    <CodeEditorResizeable
                                        language={
                                            cell.type === 'component' && cell.tagName === 'PythonV2' ? 'python' : 'sql'
                                        }
                                        value={code}
                                        minHeight="10rem"
                                        maxHeight="25vh"
                                        allowManualResize={false}
                                        options={{ readOnly: true, minimap: { enabled: false } }}
                                    />
                                )}
                                <details>
                                    <summary className="cursor-pointer">Upstream notebook dependencies</summary>
                                    {selected.upstream.length ? (
                                        <ul className="my-2">
                                            {selected.upstream.map((node) => (
                                                <li key={node.nodeId}>
                                                    <LemonButton
                                                        size="small"
                                                        type="tertiary"
                                                        onClick={() => onSource(node.nodeId)}
                                                    >
                                                        {node.title || node.exports.join(', ') || node.nodeId}
                                                    </LemonButton>
                                                </li>
                                            ))}
                                        </ul>
                                    ) : (
                                        <p className="mt-2 mb-0 text-secondary">
                                            No upstream notebook cells were detected.
                                        </p>
                                    )}
                                </details>
                            </>
                        )}
                    </>
                )}
                <details>
                    <summary className="cursor-pointer">Current inputs</summary>
                    <LemonTable
                        dataSource={variables}
                        rowKey="name"
                        size="small"
                        className="mt-2"
                        emptyState="This app has no input variables."
                        columns={[
                            {
                                title: 'Input',
                                dataIndex: 'name',
                                render: (_, variable) => <span className="break-all">{variable.name}</span>,
                            },
                            {
                                title: 'Value',
                                render: (_, variable) => (
                                    <span className="break-all">{JSON.stringify(variable.value)}</span>
                                ),
                            },
                        ]}
                    />
                </details>
            </div>
        </LemonModal>
    )
}

export function NotebookAppViewerSourceInspector({
    viewer,
    onSource,
    onClose,
}: {
    viewer: ViewerProps
    onSource: (nodeId: string) => void
    onClose: () => void
}): JSX.Element | null {
    const { release, variables, results, privateCells, resultsLoading, dirty } = useValues(
        notebookAppViewerLogic(viewer)
    )
    return release ? (
        <NotebookAppSourceInspector
            shortId={viewer.shortId}
            markdown={release.markdown}
            layout={release.layout}
            variables={variables}
            outputs={results?.outputs}
            privateCells={privateCells}
            updatedAt={results && Object.keys(results.outputs).length ? results.updatedAt : undefined}
            resultsAsOf={release.results_as_of}
            busy={resultsLoading}
            dirty={dirty}
            onSource={onSource}
            onClose={onClose}
        />
    ) : null
}
