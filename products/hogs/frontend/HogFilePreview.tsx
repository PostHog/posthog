import './hogResources.scss'

import { useMemo, useState } from 'react'

import { Button, ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import { JSONViewer } from 'lib/components/JSONViewer'
import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'

import { readHogFile } from './hogFileData'

export function HogFilePreview({ path, text }: { path: string; text: string }): JSX.Element {
    const preview = useMemo(() => readHogFile(path, text), [path, text])
    const [chosen, setChosen] = useState<string>()
    const [page, setPage] = useState(0)
    const pageSize = 40
    const modes = [
        ...(preview.report !== undefined ? ['Report'] : []),
        ...(preview.table ? ['Table'] : []),
        ...(preview.tree ? ['Tree'] : []),
        ...(preview.records ? ['Records'] : []),
        ...(/\.(?:md|markdown)$/i.test(path) ? [] : ['Source']),
    ]
    const mode = chosen && modes.includes(chosen) ? chosen : modes[0]
    const numericColumns = (preview.table?.[0] ?? []).map((_, column) =>
        (preview.table ?? [])
            .slice(1)
            .every((row) => row[column] === undefined || row[column] === '' || /^-?[\d,.]+%?$/.test(row[column]))
    )
    const rowCount =
        mode === 'Table' ? (preview.table?.length ?? 1) - 1 : mode === 'Records' ? (preview.records?.length ?? 0) : 0
    return (
        <div className="my-3 min-w-0">
            {modes.length > 1 && (
                <ToggleGroup
                    variant="outline"
                    size="sm"
                    aria-label="File view"
                    className="mb-3"
                    value={[mode]}
                    onValueChange={(next: string[]) => {
                        if (next[0]) {
                            setChosen(next[0])
                            setPage(0)
                        }
                    }}
                >
                    {modes.map((m) => (
                        <ToggleGroupItem key={m} value={m}>
                            {m}
                        </ToggleGroupItem>
                    ))}
                </ToggleGroup>
            )}
            {preview.error && <p role="status">Could not read the file structure. {preview.error}</p>}
            {mode === 'Source' ? (
                <>
                    <pre className="overflow-auto whitespace-pre-wrap break-words">{text.slice(0, 80000)}</pre>
                    {text.length > 80000 && <p>Showing the first 80,000 characters.</p>}
                </>
            ) : mode === 'Report' && preview.report !== undefined ? (
                <LazyLemonMarkdown disableImages="all" disableMentions>
                    {preview.report}
                </LazyLemonMarkdown>
            ) : mode === 'Tree' && preview.tree ? (
                <JSONViewer src={preview.tree} collapsed={2} />
            ) : mode === 'Table' && preview.table ? (
                <div className="overflow-x-auto">
                    <table className="HogsFileTable">
                        <thead>
                            <tr>
                                {preview.table[0]?.map((col, i) => (
                                    <th key={i} data-numeric={numericColumns[i] || undefined}>
                                        {col}
                                    </th>
                                ))}
                            </tr>
                        </thead>
                        <tbody>
                            {preview.table.slice(page * pageSize + 1, (page + 1) * pageSize + 1).map((row, i) => (
                                <tr key={i}>
                                    {row.map((cell, j) => (
                                        <td key={j} data-numeric={numericColumns[j] || undefined}>
                                            {cell}
                                        </td>
                                    ))}
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            ) : (
                <div>
                    {preview.records?.slice(page * pageSize, (page + 1) * pageSize).map((line, i) => (
                        <details key={page * pageSize + i} className="border-b p-2">
                            <summary className="cursor-pointer">Record {page * pageSize + i + 1}</summary>
                            <pre className="whitespace-pre-wrap break-words">{line}</pre>
                        </details>
                    ))}
                </div>
            )}
            {rowCount > pageSize && (
                <div className="mt-2 flex items-center justify-end gap-2">
                    <span>
                        {page * pageSize + 1}–{Math.min((page + 1) * pageSize, rowCount)} of {rowCount}
                    </span>
                    <Button disabled={!page} onClick={() => setPage(page - 1)}>
                        Previous
                    </Button>
                    <Button disabled={(page + 1) * pageSize >= rowCount} onClick={() => setPage(page + 1)}>
                        Next
                    </Button>
                </div>
            )}
        </div>
    )
}
