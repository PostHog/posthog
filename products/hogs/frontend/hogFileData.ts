import Papa from 'papaparse'
import { parseAllDocuments } from 'yaml'

export interface FileData {
    report?: string
    table?: string[][]
    tree?: object
    records?: string[]
    error?: string
}

function record(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function cell(value: unknown): string {
    if (value == null) {
        return ''
    }
    return typeof value === 'string' ? value : JSON.stringify(value)
}

function table(value: unknown): string[][] | undefined {
    if (record(value) && Array.isArray(value.columns) && Array.isArray(value.rows)) {
        const cols = value.columns.slice(0, 200).map(cell)
        if (
            cols.length &&
            value.rows
                .slice(0, 201)
                .every((row) => Array.isArray(row) && row.length <= (value.columns as unknown[]).length)
        ) {
            return [cols, ...value.rows.slice(0, 201).map((row) => cols.map((_, i) => cell(row[i])))]
        }
    }
    const rows = Array.isArray(value) ? value : record(value) ? value.results : null
    if (!Array.isArray(rows) || !rows.length) {
        return undefined
    }
    const records = rows.slice(0, 201)
    if (!records.every(record)) {
        return undefined
    }
    const cols = [...new Set(records.flatMap((row) => Object.keys(row)))].sort().slice(0, 200)
    return cols.length ? [cols, ...records.map((row) => cols.map((col) => cell(row[col])))] : undefined
}

export function readHogFile(path: string, text: string): FileData {
    const ext = path.split('.').at(-1)?.toLowerCase()
    const source = text.replace(/^\uFEFF/, '')
    if (ext === 'md' || ext === 'markdown') {
        return { report: source }
    }
    if (ext === 'csv' || ext === 'tsv') {
        const parsed = Papa.parse<string[]>(source, { delimiter: ext === 'tsv' ? '\t' : ',', skipEmptyLines: true })
        return parsed.errors.length ? { error: parsed.errors[0].message } : { table: parsed.data }
    }
    if (ext === 'jsonl' || ext === 'ndjson') {
        return { records: source.split(/\r?\n/).filter((line) => line.trim()) }
    }
    if (!['json', 'yaml', 'yml'].includes(ext ?? '')) {
        return {}
    }
    try {
        let value: unknown
        if (ext === 'json') {
            value = JSON.parse(source)
        } else {
            const docs = parseAllDocuments(source).map((doc) => {
                if (doc.errors.length) {
                    throw doc.errors[0]
                }
                return doc.toJS()
            })
            value = docs.length === 1 ? docs[0] : docs
        }
        let report: string | undefined
        if (path.startsWith('Routine results/') && record(value)) {
            if (value.structuredContent && typeof value.structuredContent === 'object') {
                value = value.structuredContent
            } else if (
                Array.isArray(value.content) &&
                value.content.length &&
                value.content.every((b) => b?.type === 'text' && typeof b.text === 'string')
            ) {
                const blocks: string[] = value.content.map((b) => b.text)
                try {
                    const parts: unknown[] = blocks.map((text) => JSON.parse(text))
                    if (parts.every((v) => v && typeof v === 'object')) {
                        value = parts.length === 1 ? parts[0] : parts
                    } else {
                        report = blocks.join('\n\n')
                    }
                } catch {
                    report = blocks.join('\n\n')
                }
            }
        }
        return { tree: value !== null && typeof value === 'object' ? value : undefined, table: table(value), report }
    } catch (cause) {
        return { error: cause instanceof Error ? cause.message : 'Could not read the file structure.' }
    }
}

export function hogFilePath(path: string): string {
    return path.split('/').map(encodeURIComponent).join('/')
}

export function hogFileRevision(value: string | null): string | null {
    return value !== null && /^[1-9]\d*$/.test(value) ? value : null
}

export function hogFileContentUrl(file: { url: string; artifact?: unknown }, revision: string | null): string {
    return !file.artifact && revision ? file.url + '?revision=' + revision : file.url
}
