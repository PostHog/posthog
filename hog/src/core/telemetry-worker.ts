import { EXIT_SUCCESS } from './errors'
import { parseJsonOrUndefined } from './json'
import { SEND_TIMEOUT_MS, sendTelemetry, TelemetryBatch } from './telemetry'

// `index.ts` checks for this before parsing the command line, so no command may take this name.
export const TELEMETRY_WORKER_ARG = 'telemetry-worker'

export async function runTelemetryWorker(): Promise<void> {
    setTimeout(() => process.exit(EXIT_SUCCESS), SEND_TIMEOUT_MS + 1000).unref()
    try {
        const body = await new Response(Bun.stdin.stream()).text()
        const batch = parseJsonOrUndefined(body, TelemetryBatch)
        if (batch !== undefined) {
            await sendTelemetry(fetch, batch)
        }
    } catch {
        // No retry, so a worker never outlives its timeout.
    }
    process.exit(EXIT_SUCCESS)
}
