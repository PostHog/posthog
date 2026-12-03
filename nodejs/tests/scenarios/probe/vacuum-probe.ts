import type { Client } from 'pg'

import { PROBE_TIMEOUT_MS, withPostgres } from '../environment/stack'

export type VacuumSample = {
    liveTuples: number
    deadTuples: number
    autovacuums: number
    vacuums: number
    lastAutovacuumAt: number | null
    vacuumingSince: number | null
    untrackedWorkers: number
    heapBytes: number
    toastBytes: number
    indexBytes: Record<string, number>
    oldestXminAge: number | null
    idleInTransactionSeconds: number | null
    indexReads: Record<string, IndexReads>
}

export type IndexReads = { blocksRead: number; blocksHit: number; tuplesRead: number }

export type VacuumSettings = {
    settings: Record<string, string>
    storage: Record<string, string[] | null>
    statsHidden: boolean
}

export type VacuumRead = { at: number } & (VacuumSample | { error: string })

export type VacuumSettingsRead = VacuumSettings | { error: string }

export interface VacuumProbe {
    sample(): Promise<VacuumSample>
    read(): Promise<VacuumRead>
    settings(): Promise<VacuumSettings>
}

type SampleRow = Record<Exclude<keyof VacuumSample, 'indexBytes' | 'indexReads'>, string | null> & {
    indexBytes: Record<string, number>
    indexReads: Record<string, IndexReads>
}

const numberOrNull = (value: string | null): number | null => (value === null ? null : Number(value))

export function createVacuumProbe(cyclotronUrl: string, now: () => number = Date.now): VacuumProbe {
    const connected = <T>(run: (client: Client) => Promise<T>, settled?: () => void): Promise<T> =>
        withPostgres(run, cyclotronUrl, PROBE_TIMEOUT_MS, settled)
    const probe = {
        sample: (settled?: () => void): Promise<VacuumSample> =>
            connected(async (client) => {
                const { rows } = await client.query<SampleRow>(
                    `SELECT
                         s.n_live_tup AS "liveTuples",
                         s.n_dead_tup AS "deadTuples",
                         s.autovacuum_count AS autovacuums,
                         s.vacuum_count AS vacuums,
                         extract(epoch FROM s.last_autovacuum) * 1000 AS "lastAutovacuumAt",
                         (SELECT extract(epoch FROM min(a.query_start)) * 1000
                          FROM pg_stat_progress_vacuum p JOIN pg_stat_activity a ON a.pid = p.pid
                          WHERE p.datid = (SELECT oid FROM pg_database WHERE datname = current_database())
                            AND p.relid = s.relid AND a.backend_type = 'autovacuum worker') AS "vacuumingSince",
                         (SELECT count(*) FROM pg_stat_activity a
                          WHERE a.datid = (SELECT oid FROM pg_database WHERE datname = current_database())
                            AND a.backend_type = 'autovacuum worker' AND a.state = 'disabled') AS "untrackedWorkers",
                         pg_relation_size(s.relid) AS "heapBytes",
                         coalesce(pg_total_relation_size(nullif(c.reltoastrelid, 0)), 0) AS "toastBytes",
                         (SELECT coalesce(json_object_agg(i.indexrelname, pg_relation_size(i.indexrelid)), '{}')
                          FROM pg_stat_user_indexes i WHERE i.relid = s.relid) AS "indexBytes",
                         (SELECT max(greatest(age(a.backend_xmin), age(a.backend_xid)))
                          FROM pg_stat_activity a
                          WHERE a.datname = current_database() AND a.backend_type = 'client backend'
                            AND a.pid <> pg_backend_pid()) AS "oldestXminAge",
                         (SELECT extract(epoch FROM clock_timestamp() - min(a.xact_start))
                          FROM pg_stat_activity a
                          WHERE a.datname = current_database() AND a.state LIKE 'idle in transaction%'
                            AND a.pid <> pg_backend_pid()) AS "idleInTransactionSeconds",
                         (SELECT coalesce(json_object_agg(i.indexrelname, json_build_object(
                              'blocksRead', coalesce(io.idx_blks_read, 0),
                              'blocksHit', coalesce(io.idx_blks_hit, 0),
                              'tuplesRead', i.idx_tup_read)), '{}')
                          FROM pg_stat_user_indexes i JOIN pg_statio_user_indexes io ON io.indexrelid = i.indexrelid
                          WHERE i.relid = s.relid) AS "indexReads"
                     FROM pg_stat_user_tables s JOIN pg_class c ON c.oid = s.relid
                     WHERE s.relid = 'cyclotron_jobs'::regclass`
                )
                const [row] = rows
                return {
                    liveTuples: Number(row.liveTuples),
                    deadTuples: Number(row.deadTuples),
                    autovacuums: Number(row.autovacuums),
                    vacuums: Number(row.vacuums),
                    lastAutovacuumAt: numberOrNull(row.lastAutovacuumAt),
                    vacuumingSince: numberOrNull(row.vacuumingSince),
                    untrackedWorkers: Number(row.untrackedWorkers),
                    heapBytes: Number(row.heapBytes),
                    toastBytes: Number(row.toastBytes),
                    indexBytes: row.indexBytes,
                    oldestXminAge: numberOrNull(row.oldestXminAge),
                    idleInTransactionSeconds: numberOrNull(row.idleInTransactionSeconds),
                    indexReads: row.indexReads,
                }
            }, settled),
        read: async (): Promise<VacuumRead> => {
            let settledAt: number | undefined
            try {
                const sample = await probe.sample(() => (settledAt = now()))
                return { ...sample, at: settledAt ?? now() }
            } catch (error) {
                return { at: settledAt ?? now(), error: error instanceof Error ? error.message : String(error) }
            }
        },
        settings: () =>
            withPostgres(async (client) => {
                const settings = await client.query<{ name: string; value: string }>(
                    `SELECT name, current_setting(name) AS value
                     FROM pg_settings
                     WHERE name LIKE 'autovacuum%' OR name LIKE 'vacuum%' OR name = 'maintenance_work_mem'`
                )
                const storage = await client.query<{ name: string; options: string[] | null }>(
                    `SELECT c.relname AS name, c.reloptions AS options
                     FROM pg_class c
                     WHERE c.oid = 'cyclotron_jobs'::regclass
                        OR c.oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = 'cyclotron_jobs'::regclass)`
                )
                const hidden = await client.query<{ hidden: boolean }>(
                    `SELECT EXISTS (
                         SELECT 1 FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND backend_type IS NULL
                     ) AS hidden`
                )
                return {
                    settings: Object.fromEntries(settings.rows.map(({ name, value }) => [name, value])),
                    storage: Object.fromEntries(storage.rows.map(({ name, options }) => [name, options])),
                    statsHidden: hidden.rows[0].hidden,
                }
            }, cyclotronUrl),
    }
    return probe
}
