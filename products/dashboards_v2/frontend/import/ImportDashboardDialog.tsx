import './ImportDashboardDialog.css'

import posthog from 'posthog-js'
import { useEffect, useMemo, useRef, useState } from 'react'

import {
    Button,
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Textarea,
} from '@posthog/quill'

import type { Dashboard } from '../dashboard/document/dashboardTypes'
import type { FilterSpec } from '../filters/filterSpec'
import type { PanelTypeSpec } from '../panels/core/panelSpec'
import { type ImportReport, tileCounts } from './core/importReport'
import { ImportReportSummary } from './ImportReportSummary'
import { importDashboard } from './service/importDashboard'

// Stages go under `import_step`, not `step`: PostHog's own project types `step` as numeric, so string stages break down as no value.
const IMPORT_EVENT = 'dashboard v2 import'

function reportProperties(report: ImportReport): Record<string, string | number> {
    const counts = tileCounts(report)
    return {
        source: report.source,
        tiles_mapped: counts.mapped,
        tiles_partial: counts.partial,
        tiles_unsupported: counts.unsupported,
        queries_total: report.queries.total,
        queries_translated: report.queries.translated,
    }
}

export function ImportDashboardDialog({
    open,
    onClose,
    onOpenBoard,
    filterKinds,
    panels,
}: {
    open: boolean
    /** The filter kinds the host's boards can hold, so an exported board using them opens. */
    filterKinds?: FilterSpec[]
    /** The panel types the host's boards can hold, so an exported board using them opens. */
    panels?: PanelTypeSpec[]
    onClose: () => void
    onOpenBoard: (dashboard: Dashboard) => void
}): JSX.Element {
    const [text, setText] = useState('')
    const [readError, setReadError] = useState<string | null>(null)
    const [reading, setReading] = useState(false)
    const fileInput = useRef<HTMLInputElement>(null)
    // Bumped by every edit and close, so a file read that finishes later can't overwrite newer input.
    const inputVersion = useRef(0)
    const replaceText = (next: string): void => {
        inputVersion.current += 1
        setReading(false)
        setReadError(null)
        setText(next)
    }
    const readFile = (file: File): void => {
        const version = ++inputVersion.current
        setReading(true)
        file.text().then(
            (contents) => {
                if (version === inputVersion.current) {
                    setReading(false)
                    setReadError(null)
                    setText(contents)
                }
            },
            () => {
                if (version === inputVersion.current) {
                    setReading(false)
                    setText('')
                    setReadError(`Couldn't read ${file.name}. Try uploading it again.`)
                }
            }
        )
    }
    const result = useMemo(
        () => (text.trim() ? importDashboard(text, filterKinds, panels) : null),
        [text, filterKinds, panels]
    )
    // The report updates on every keystroke, so each outcome is sent once per time the dialog opens.
    const captured = useRef(new Set<string>())
    useEffect(() => {
        if (open) {
            captured.current.clear()
            posthog.capture(IMPORT_EVENT, { import_step: 'opened' })
        }
    }, [open])
    useEffect(() => {
        if (!open || !result) {
            return
        }
        const step = 'report' in result ? 'converted' : 'failed'
        if (!captured.current.has(step)) {
            captured.current.add(step)
            posthog.capture(
                IMPORT_EVENT,
                'report' in result ? { import_step: step, ...reportProperties(result.report) } : { import_step: step }
            )
        }
    }, [open, result])
    const close = (): void => {
        replaceText('')
        onClose()
    }

    return (
        <Dialog open={open} onOpenChange={(isOpen) => !isOpen && close()}>
            <DialogContent className="ImportDashboardDialog" data-attr="dashboard-v2-import">
                <DialogHeader>
                    <DialogTitle>Import a dashboard</DialogTitle>
                    <DialogDescription>
                        Paste or upload a PostHog, Grafana or New Relic dashboard's JSON. Queries are converted to run
                        on PostHog, and anything that can't be is kept as a note on its tile.
                    </DialogDescription>
                </DialogHeader>
                <DialogBody>
                    <div className="ImportDashboardDialog__body">
                        <Textarea
                            aria-label="Dashboard JSON"
                            placeholder='{"title": "...", "panels": [...]}'
                            className="font-mono text-xs min-h-40 max-h-60"
                            value={text}
                            onChange={(event) => replaceText(event.target.value)}
                            data-attr="dashboard-v2-import-json"
                        />
                        <div>
                            <Button
                                variant="outline"
                                size="sm"
                                onClick={() => fileInput.current?.click()}
                                data-attr="dashboard-v2-import-upload"
                            >
                                Upload a file
                            </Button>
                            <input
                                ref={fileInput}
                                type="file"
                                accept=".json,.txt,application/json,text/plain"
                                className="hidden"
                                onChange={(event) => {
                                    const file = event.target.files?.[0]
                                    event.target.value = ''
                                    if (file) {
                                        readFile(file)
                                    }
                                }}
                            />
                        </div>
                        {readError && <p className="m-0 text-sm text-danger">{readError}</p>}
                        {result && 'error' in result && <p className="m-0 text-sm text-danger">{result.error}</p>}
                        {result && 'report' in result && (
                            <div className="max-h-80 overflow-y-auto">
                                <ImportReportSummary report={result.report} />
                            </div>
                        )}
                    </div>
                </DialogBody>
                <DialogFooter>
                    <Button variant="outline" onClick={close} data-attr="dashboard-v2-import-cancel">
                        Cancel
                    </Button>
                    {/* TODO(https://github.com/PostHog/posthog/pull/144039): offer opening the import as a new board. Until then it
                        replaces the open board, and a saved board saves the import over itself. */}
                    <Button
                        variant="primary"
                        disabledReason={
                            reading
                                ? 'Reading the file'
                                : result && 'dashboard' in result
                                  ? undefined
                                  : 'Paste or upload a dashboard first'
                        }
                        onClick={() => {
                            if (!reading && result && 'dashboard' in result) {
                                posthog.capture(IMPORT_EVENT, {
                                    import_step: 'board opened',
                                    ...reportProperties(result.report),
                                })
                                onOpenBoard(result.dashboard)
                                close()
                            }
                        }}
                        data-attr="dashboard-v2-import-open"
                    >
                        Import
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
