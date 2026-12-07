import { createHash, randomUUID } from 'node:crypto'
import type { EventMessage } from 'posthog-node'
import { z } from 'zod'

import type { AccessKey } from '@/posthog/access-key'
import { posthogFile, type Credentials } from '@/posthog/credentials'
import { INGESTION_HOSTS } from '@/posthog/host'
import { cloudIdentity, isCloudHost } from '@/posthog/identity'
import { detectInstallMethod, type InstallKind } from '@/updates/install-method'
import { VERSION } from '@/version'

import type { Mode } from './agent'
import { detectCi, isRunningInCI } from './ci'
import { JsonObject } from './json'
import type { Runtime } from './runtime'

// PostHog's own project, where posthog-cli release builds send their events too.
export const DEFAULT_TELEMETRY_TOKEN = 'sTMFPsFhdP1Ssg'

// posthog-cli's timeout. A CLI must not hang on its own analytics.
export const SEND_TIMEOUT_MS = 5000
const ID_FILE = 'hog-telemetry-id'
// posthog-node fills these from the user's environment (POSTHOG_RELEASE_ID) and OpenTelemetry context, which describe
// whatever app the user runs, not hog.
const SDK_ENVIRONMENT_PROPERTIES = ['$release_id', '$trace_id', '$span_id']

export const TelemetryEvent = z.object({
    event: z.string(),
    timestamp: z.string(),
    distinct_id: z.string(),
    properties: JsonObject,
    options: JsonObject,
    groups: z.record(z.string(), z.string()).optional(),
})
export type TelemetryEvent = z.infer<typeof TelemetryEvent>

export const TelemetryBatch = z.object({ token: z.string(), batch: z.array(TelemetryEvent).min(1) })
export type TelemetryBatch = z.infer<typeof TelemetryBatch>

export interface SendResult {
    sent: boolean
    error?: string
}

// One send, no retry, capped at SEND_TIMEOUT_MS, so neither the CLI nor its worker waits on analytics.
export async function sendTelemetry(
    fetch: (url: string, init: RequestInit) => Promise<Response>,
    { token, batch }: TelemetryBatch
): Promise<SendResult> {
    const { PostHog } = await import('posthog-node')
    let error: string | undefined
    const client = new PostHog(token, {
        host: String(INGESTION_HOSTS.us),
        fetch: (url, init) => fetch(url, init as RequestInit),
        flushAt: batch.length,
        flushInterval: 0,
        captureMaxRetries: 0,
        requestTimeout: SEND_TIMEOUT_MS,
        captureCompression: 'none',
        // hog runs on a person's machine, so keep the GeoIP lookup and leave out $is_server, as before.
        disableGeoip: false,
        isServer: false,
        beforeSend: (message) => ({
            ...message,
            properties: Object.fromEntries(
                Object.entries(message.properties ?? {}).filter(([key]) => !SDK_ENVIRONMENT_PROPERTIES.includes(key))
            ),
        }),
    })
    client.on('error', (cause: unknown) => {
        error ??= cause instanceof Error ? cause.message : String(cause)
    })
    for (const { event, timestamp, distinct_id, properties, options, groups } of batch) {
        client.capture({
            event,
            distinctId: distinct_id,
            properties,
            // Option values are JSON from this module's own events, which the schema checks only as an object.
            options: options as EventMessage['options'],
            groups,
            timestamp: new Date(timestamp),
        })
    }
    await client.shutdown(SEND_TIMEOUT_MS)
    return error === undefined ? { sent: true } : { sent: false, error }
}

interface QueuedEvent {
    event: string
    properties: Record<string, unknown>
    timestamp: string
}

interface Sender {
    distinctId: string
    installId: string
    identified: boolean
    properties: Record<string, unknown>
    options: Record<string, unknown>
    groups?: Record<string, string>
}

export interface SentEvent {
    sent: boolean
    identified: boolean
}

// Usage events for the PostHog team. They belong to the PostHog Cloud user whose key hog uses, and
// to a random install ID otherwise. Events carry no argument or option values and no error messages,
// only names, counts and error codes.
export class Telemetry {
    private readonly queue: QueuedEvent[] = []
    private enabled: boolean
    private loggedIn: AccessKey | undefined
    readonly invocationId = randomUUID()
    private installKind: Promise<InstallKind | null> | undefined
    commandName: string | undefined
    credentials: (() => Promise<Credentials>) | undefined
    // Properties for this run's usage event, which cli.ts sends when the run ends. A command adds
    // them while it runs, so they go out even when it then fails.
    private readonly run: Record<string, unknown> = {}
    // Events other code still builds, such as the API tool library's, which must be queued before
    // the batch goes out.
    private readonly pending: (() => Promise<void>)[] = []

    constructor(
        private readonly runtime: Runtime,
        private readonly mode: Mode,
        enabled: boolean
    ) {
        this.enabled = enabled && runtime.telemetryToken !== undefined
    }

    get isEnabled(): boolean {
        return this.enabled
    }

    disable(): void {
        this.enabled = false
        this.queue.length = 0
    }

    capture(event: string, properties: Record<string, unknown> = {}): void {
        if (this.enabled) {
            this.queue.push({ event, properties, timestamp: new Date(this.runtime.now()).toISOString() })
        }
    }

    describeRun(properties: Record<string, unknown>): void {
        Object.assign(this.run, properties)
    }

    get runProperties(): Readonly<Record<string, unknown>> {
        return this.run
    }

    waitBeforeSending(task: () => Promise<void>): void {
        this.pending.push(task)
    }

    // The run logged in as `key`, so its events belong to that user, and so do the install ID's
    // earlier events, such as the ones a person sent before they had an account.
    loggedInAs(key: AccessKey): void {
        this.loggedIn = key
    }

    async flush(debug = false): Promise<void> {
        if (!this.enabled) {
            return
        }

        await Promise.all(this.pending.splice(0).map((task) => task()))

        if (this.queue.length === 0) {
            return
        }

        const sender = await this.sender()
        if (this.loggedIn && sender.identified) {
            this.queue.unshift({
                event: '$identify',
                properties: { $anon_distinct_id: sender.installId },
                timestamp: new Date(this.runtime.now()).toISOString(),
            })
        }

        const batch = this.queue.splice(0).map(({ event, properties, timestamp }) => ({
            event,
            timestamp,
            distinct_id: sender.distinctId,
            properties: { ...sender.properties, ...properties },
            options: sender.options,
            ...(sender.groups ? { groups: sender.groups } : {}),
        }))
        // Attempt to send telemetry in the background, except if:
        //   1. we're in debug mode, where we need to print the result
        //   2. we're in CI where we can just take a bit longer to avoid the job being killed
        //
        // If attempting to send it in the background fails then let's just send it inline
        if (!debug && !isRunningInCI(this.runtime.env)) {
            const backgroundJobCreated = await this.runtime.sendTelemetryInBackground?.(this.body(batch))

            if (backgroundJobCreated) {
                return
            }
        }

        await this.post(batch, debug)
    }

    // Sends one event a person asked hog to send, such as feedback, at once and outside the usage
    // queue. Unless it belongs to the person's PostHog user, it goes out under an ID of its own, with
    // no install ID or invocation ID: an earlier login can have linked the install ID to that user,
    // and this run's usage event pairs the invocation ID with the install ID.
    async send(event: string, properties: Record<string, unknown>, debug = false): Promise<SentEvent> {
        if (this.runtime.telemetryToken === undefined) {
            return { sent: false, identified: false }
        }

        const known = this.enabled ? await this.sender() : undefined
        const sender: Sender = known?.identified
            ? known
            : {
                  distinctId: randomUUID(),
                  installId: '',
                  identified: false,
                  properties: {
                      ...this.commonProperties(),
                      install_method: await this.installMethod(),
                      invocation_id: undefined,
                  },
                  options: { process_person_profile: false },
              }
        const sent = await this.post(
            [
                {
                    event,
                    timestamp: new Date(this.runtime.now()).toISOString(),
                    distinct_id: sender.distinctId,
                    properties: { ...sender.properties, ...properties },
                    options: sender.options,
                    ...(sender.groups ? { groups: sender.groups } : {}),
                },
            ],
            debug
        )
        return { sent, identified: sent && sender.identified }
    }

    private async sender(): Promise<Sender> {
        const key = this.loggedIn ?? (await this.credentials?.().catch(() => undefined))?.key
        const identity = key ? await cloudIdentity(this.runtime, key) : undefined
        const installId = await this.installId()
        const workload = key?.workload && isCloudHost(key.host) ? key.workload : undefined
        // Each CI run is a new machine, and the hash keeps the repository ID out of the event.
        const workloadId =
            workload &&
            `workload_${createHash('sha256').update(`${key?.host}\n${workload.provider}\n${workload.subject}`).digest('hex').slice(0, 32)}`
        const groups = Object.fromEntries(
            Object.entries({
                organization: identity?.organization ?? workload?.organization,
                project: identity?.project,
            }).filter((entry): entry is [string, string] => entry[1] !== undefined)
        )

        return {
            distinctId: identity?.distinctId ?? workloadId ?? installId,
            installId,
            identified: identity?.distinctId !== undefined,
            properties: {
                ...this.commonProperties(),
                install_method: await this.installMethod(),
                install_id: installId,
                // A self-hosted project ID means nothing in PostHog Cloud and would tie the install to that instance.
                env_id: key && isCloudHost(key.host) ? key.projectId : null,
                credential_type: key?.status().kind ?? null,
                ...(workload ? { workload_provider: workload.provider } : {}),
            },
            options: identity?.distinctId ? {} : { process_person_profile: false },
            ...(Object.keys(groups).length > 0 ? { groups } : {}),
        }
    }

    private async post(batch: TelemetryEvent[], debug: boolean): Promise<boolean> {
        const token = this.runtime.telemetryToken
        if (token === undefined) {
            return false
        }
        let result: SendResult
        try {
            result = await sendTelemetry(this.runtime.fetch, { token, batch })
        } catch (error) {
            result = { sent: false, error: error instanceof Error ? error.message : String(error) }
        }
        if (debug) {
            this.runtime.writeStderr(
                result.sent ? `[debug] telemetry: sent ${batch.length} events\n` : '[debug] telemetry: not sent\n'
            )
        }
        return result.sent
    }

    private body(batch: TelemetryEvent[]): string {
        return JSON.stringify({ token: this.runtime.telemetryToken, batch })
    }

    private commonProperties(): Record<string, unknown> {
        const env = this.runtime.env
        const ci = detectCi(env)
        return {
            $lib: 'hog',
            $lib_version: VERSION,
            cli: 'hog',
            cli_version: VERSION,
            invocation_id: this.invocationId,
            command_name: this.commandName,
            os: process.platform,
            arch: process.arch,
            runtime_version: process.versions.bun,
            is_ci: isRunningInCI(env),
            ci_provider: ci.provider,
            ci_runner: ci.runner,
            is_terminal: this.runtime.stdoutIsTTY,
            agent: this.mode.agent ?? null,
            output_format: this.mode.format,
        }
    }

    // Only the kind leaves the machine: the path can hold a user name or a project's folder.
    private installMethod(): Promise<InstallKind | null> {
        this.installKind ??= detectInstallMethod(this.runtime).then(
            (method) => method.kind,
            () => null
        )
        return this.installKind
    }

    // A random ID kept next to the credentials, so usage counts machines instead of runs. It says
    // nothing about the person. Without a home folder, each run counts on its own.
    private async installId(): Promise<string> {
        let path: string
        try {
            path = posthogFile(this.runtime, ID_FILE)
        } catch {
            return this.invocationId
        }
        try {
            const stored = (await this.runtime.readFile(path)).trim()
            if (stored) {
                return stored
            }
        } catch {
            // No ID yet.
        }
        const id = randomUUID()
        try {
            await this.runtime.writePrivateFile(path, `${id}\n`)
        } catch {
            return this.invocationId
        }
        return id
    }
}
