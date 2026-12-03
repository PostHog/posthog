import { useActions, useMountedLogic, useValues } from 'kea'
import { useMemo } from 'react'

import { IconInfo } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonCheckbox, LemonDialog, LemonSelect, Tooltip } from '@posthog/lemon-ui'

import type { NotebookBlockNode } from 'lib/components/MarkdownNotebook/types'
import { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import type { NotebookVariable } from 'scenes/notebooks/Notebook/notebookVariables'
import { teamLogic } from 'scenes/teamLogic'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'
import { appCellTitle, canvasExportSources, newAppBlock } from './notebookAppLayout'
import { canvasExportOptions } from './notebookCanvasExports'
import { notebookCanvasSettingsLogic } from './notebookCanvasSettingsLogic'

export function NotebookCanvasSettings({
    layout,
    cells,
    markdown,
    variables,
    onChange,
    onSource,
}: {
    layout: NotebookAppLayoutApi
    cells: NotebookBlockNode[]
    markdown: string
    variables: NotebookVariable[]
    onChange: (layout: NotebookAppLayoutApi) => void
    onSource: (id: string) => void
}): JSX.Element | null {
    const root = layout.blocks.find((block) => block.canvas_exports !== undefined)
    const { shortId } = useMountedLogic(notebookLogic).props
    const { currentTeamId } = useValues(teamLogic)
    const logic = notebookCanvasSettingsLogic({ projectId: currentTeamId, shortId, nodeId: root?.node_id })
    const { status, statusLoading, statusFailed } = useValues(logic)
    const { loadStatus } = useActions(logic)
    const hasCanvas = !!root
    const sources = useMemo(() => (hasCanvas ? canvasExportSources(markdown, cells) : []), [cells, markdown, hasCanvas])
    const exportOptions = useMemo(() => canvasExportOptions(sources, status), [sources, status])
    const widgets = cells.filter((cell) => cell.type === 'component' && cell.tagName === 'Widget')
    if (!widgets.length && !root) {
        return null
    }
    const tab = layout.tabs[0]
    const inputs = layout.blocks.filter((block) => block.kind === 'input')
    const exports = root?.canvas_exports ?? []
    function chooseCanvas(nodeId: string): void {
        if (nodeId === root?.node_id) {
            return
        }
        const apply = (): void =>
            onChange({
                ...layout,
                presentation: 'canvas',
                full_width: true,
                tabs: [tab],
                blocks: [
                    ...inputs.map((block) => ({ ...block, tab_id: tab.id })),
                    newAppBlock('cell', tab.id, { node_id: nodeId, display: 'output', canvas_exports: [] }),
                ],
            })
        if (layout.blocks.some((block) => block.kind !== 'input') || layout.tabs.length > 1) {
            LemonDialog.open({
                title: 'Use this widget as the app?',
                description:
                    'This widget will fill the draft app. Your input controls stay in place. Choose which query results the new widget can read.',
                primaryButton: { children: 'Use this widget', onClick: apply },
                secondaryButton: { children: 'Cancel' },
            })
        } else {
            apply()
        }
    }
    return (
        <details
            className="border rounded p-3 mb-4"
            onToggle={(event) => {
                if (event.currentTarget.open && !statusLoading) {
                    loadStatus()
                }
            }}
        >
            <summary className="cursor-pointer font-semibold">
                {root ? 'App data and controls' : 'Use an existing notebook widget'}
            </summary>
            <div className="flex items-center gap-2 flex-wrap mt-3">
                {root?.kind !== 'widget' && (
                    <>
                        <strong>Widget shown as the app</strong>
                        <LemonSelect
                            size="small"
                            aria-label="Widget shown as the app"
                            placeholder="Choose a notebook widget"
                            value={root?.node_id || undefined}
                            options={widgets.map((cell) => ({ value: cell.id, label: appCellTitle(cell) }))}
                            onChange={(id) => id && chooseCanvas(id)}
                        />
                    </>
                )}
                {root && root.kind !== 'widget' && (
                    <LemonButton size="small" onClick={() => onSource(root.node_id!)}>
                        Open widget in notebook
                    </LemonButton>
                )}
                {root && (
                    <LemonButton
                        size="small"
                        type="secondary"
                        data-attr="notebook-app-switch-to-grid"
                        onClick={() =>
                            LemonDialog.open({
                                title: 'Switch to a grid of cards?',
                                description:
                                    'This removes the app design from the draft layout and keeps your input controls. Add notebook cells as cards, or undo to restore the design.',
                                primaryButton: {
                                    children: 'Switch to grid',
                                    onClick: () => onChange({ ...layout, presentation: 'grid', blocks: inputs }),
                                },
                                secondaryButton: { children: 'Cancel' },
                            })
                        }
                    >
                        Switch to grid
                    </LemonButton>
                )}
            </div>
            {root && (
                <div className="flex flex-wrap gap-8 mt-4">
                    <fieldset className="border-0 p-0 m-0">
                        <legend className="font-semibold mb-1">
                            <span className="flex items-center gap-1">
                                Exported dataframes
                                <Tooltip title="Each selected SQL result shares all of its output columns." openOnClick>
                                    <button
                                        type="button"
                                        className="inline-flex text-secondary"
                                        aria-label="About exported dataframes"
                                    >
                                        <IconInfo />
                                    </button>
                                </Tooltip>
                            </span>
                        </legend>
                        {statusLoading && <span role="status">Loading widget data…</span>}
                        {statusFailed && (
                            <LemonBanner type="error" action={{ children: 'Retry', onClick: loadStatus }}>
                                Couldn't load widget data. Try again.
                            </LemonBanner>
                        )}
                        {!statusFailed &&
                            exportOptions.map(({ slot, source }) => {
                                const bound = exports.some(
                                    (entry) => entry.slot === slot && entry.source_node_id === source.nodeId
                                )
                                return (
                                    <LemonCheckbox
                                        key={slot}
                                        label={
                                            <span title={source.columns.map(([name]) => name).join(', ')}>{slot}</span>
                                        }
                                        checked={bound}
                                        disabledReason={statusLoading ? 'Wait for widget data to load.' : undefined}
                                        onChange={(checked) =>
                                            onChange({
                                                ...layout,
                                                blocks: layout.blocks.map((block) =>
                                                    block !== root
                                                        ? block
                                                        : {
                                                              ...root,
                                                              canvas_exports: checked
                                                                  ? [
                                                                        ...exports.filter(
                                                                            (entry) => entry.slot !== slot
                                                                        ),
                                                                        {
                                                                            slot,
                                                                            source_node_id: source.nodeId,
                                                                        },
                                                                    ]
                                                                  : exports.filter((entry) => entry.slot !== slot),
                                                          }
                                                ),
                                            })
                                        }
                                    />
                                )
                            })}
                        {!statusLoading &&
                            !statusFailed &&
                            status &&
                            exports
                                .filter(
                                    (entry) =>
                                        !exportOptions.some(
                                            ({ slot, source }) =>
                                                slot === entry.slot && source.nodeId === entry.source_node_id
                                        )
                                )
                                .map((missing) => (
                                    <LemonCheckbox
                                        key={missing.slot}
                                        checked
                                        label={`${missing.slot} (source unavailable)`}
                                        onChange={() =>
                                            onChange({
                                                ...layout,
                                                blocks: layout.blocks.map((block) =>
                                                    block === root
                                                        ? {
                                                              ...root,
                                                              canvas_exports: exports.filter(
                                                                  (entry) => entry !== missing
                                                              ),
                                                          }
                                                        : block
                                                ),
                                            })
                                        }
                                    />
                                ))}
                        {!exports.length && <span className="text-xs text-secondary">No data exported</span>}
                    </fieldset>
                    <fieldset className="border-0 p-0 m-0">
                        <legend className="font-semibold mb-1">Viewer controls</legend>
                        {variables.length === 0 && (
                            <span className="text-xs text-secondary">Add variables in the notebook.</span>
                        )}
                        {variables.map((variable) => (
                            <LemonCheckbox
                                key={variable.name}
                                label={variable.name}
                                checked={inputs.some(
                                    (input) =>
                                        input.variable === variable.name || input.table_columns?.includes(variable.name)
                                )}
                                disabledReason={
                                    inputs.some((input) => input.table_columns?.includes(variable.name))
                                        ? 'Part of a table input'
                                        : undefined
                                }
                                onChange={(checked) =>
                                    onChange({
                                        ...layout,
                                        blocks: checked
                                            ? [
                                                  ...layout.blocks,
                                                  newAppBlock('input', tab.id, {
                                                      variable: variable.name,
                                                      title: variable.name,
                                                  }),
                                              ]
                                            : layout.blocks.filter(
                                                  (block) => block.kind !== 'input' || block.variable !== variable.name
                                              ),
                                    })
                                }
                            />
                        ))}
                    </fieldset>
                </div>
            )}
        </details>
    )
}
