import type { HogQLQueryResponse } from '~/queries/schema/schema-general'

export interface QueryExecutionStats {
    memoryUsage: number | null
    readBytes: number | null
    cpuMicroseconds: number | null
    queryDurationMs: number | null
}

/** Reads the ClickHouse query log row that `dataNodeLogic.loadQueryLog` fetches. Null when there is nothing to show. */
export function getQueryExecutionStats(queryLog: HogQLQueryResponse | null): QueryExecutionStats | null {
    const row = queryLog?.results?.[0]
    const columns = queryLog?.columns || []
    if (!row || columns.length === 0) {
        return null
    }
    const read = (column: string): number | null => {
        const index = columns.indexOf(column)
        return index >= 0 ? row[index] : null
    }
    const stats = {
        memoryUsage: read('memory_usage'),
        readBytes: read('read_bytes'),
        cpuMicroseconds: read('cpu_microseconds'),
        queryDurationMs: read('query_duration_ms'),
    }
    return Object.values(stats).some((value) => value !== null) ? stats : null
}

export function formatCpuTime(microseconds: number): string {
    if (microseconds < 1000) {
        return `${microseconds}μs`
    } else if (microseconds < 1000000) {
        return `${(microseconds / 1000).toFixed(2)}ms`
    }
    return `${(microseconds / 1000000).toFixed(2)}s`
}
