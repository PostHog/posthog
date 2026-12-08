#!/usr/bin/env node
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const FLAG = '--disallow-code-generation-from-strings'
const CODEGEN_REFUSED = 'Code generation from strings disallowed'
const STOP_BEFORE_START = 'CHECK_DIST_SERVER_MODES_STOP_BEFORE_START'

const scriptPath = fileURLToPath(import.meta.url)
const nodejsDir = path.resolve(path.dirname(scriptPath), '..')
const distIndex = path.join(nodejsDir, 'dist', 'index.js')

if (process.env[STOP_BEFORE_START]) {
    const requireFromDist = createRequire(distIndex)
    requireFromDist('./common/utils/seal-intrinsics.js')
    const createServerModule = requireFromDist('./create-server.js')
    const { createServer } = createServerModule
    createServerModule.createServer = async (mode) => {
        const server = await createServer(mode)
        server.start = async () => {
            console.log(`constructed ${server.constructor.name}`)
            process.exit(0)
        }
        return server
    }
} else {
    const constructsAs = (mode, flags, serverClass) => ({
        mode,
        flags,
        expected: `constructed ${serverClass}`,
        exitCode: 0,
    })
    const refusesCodegen = (mode) => ({ mode, flags: [FLAG], expected: CODEGEN_REFUSED, exitCode: 1 })
    const cases = [
        constructsAs('cdp-api', [FLAG], 'PluginServer'),
        constructsAs('cdp-cyclotron-worker', [FLAG], 'PluginServer'),
        constructsAs('ingestion-v2', [FLAG], 'IngestionGeneralServer'),
        constructsAs('ingestion-logs', [], 'IngestionLogsServer'),
        constructsAs('ingestion-metrics', [], 'IngestionMetricsServer'),
        constructsAs('ingestion-traces', [], 'IngestionTracesServer'),
        constructsAs('evaluation-scheduler', [], 'PluginServer'),
        refusesCodegen('ingestion-logs'),
        refusesCodegen('ingestion-metrics'),
        refusesCodegen('ingestion-traces'),
        refusesCodegen('evaluation-scheduler'),
        refusesCodegen(undefined),
    ]

    const failures = cases.filter(({ mode, flags, expected, exitCode }) => {
        const { PLUGIN_SERVER_MODE: _mode, NODEJS_CAPABILITY_GROUPS: _groups, ...env } = process.env
        const child = spawnSync(process.execPath, [...flags, '--import', scriptPath, distIndex], {
            cwd: nodejsDir,
            encoding: 'utf8',
            timeout: 120_000,
            env: {
                ...env,
                ...(mode && { PLUGIN_SERVER_MODE: mode }),
                [STOP_BEFORE_START]: '1',
                NODE_ENV: 'production',
                DEBUG: '0',
                NODE_OPTIONS: '',
            },
        })
        const output = `${child.stdout}${child.stderr}`
        const passed = child.status === exitCode && output.includes(expected)
        console.log(
            `${passed ? '✅' : '❌'} ${mode ?? 'combined'} ${flags.join(' ')}: expected "${expected}", exit ${child.status}`
        )
        if (!passed) {
            console.log(output)
        }
        return !passed
    })

    if (failures.length > 0) {
        console.log(`❌ ${failures.length} of ${cases.length} checks failed against ${distIndex}`)
        process.exit(1)
    }
    console.log(`✅ all ${cases.length} checks passed against ${distIndex}`)
}
