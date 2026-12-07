import { RESOURCE_MIME_TYPE } from '@modelcontextprotocol/ext-apps/server'
import type {
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    Prompt,
    ReadResourceResult,
    Resource,
    TextResourceContents,
} from '@modelcontextprotocol/sdk/types.js'

import { getPromptsFromManifest } from '@/resources'
import { buildAppStubHtml, buildUiAppResourceMeta } from '@/resources/ui-apps'
import { UI_APPS } from '@/resources/ui-apps.generated'
import type { Env } from '@/tools/types'

import {
    ContextMillResourceCache,
    type ContextMillCacheResult,
    type SlimManifestEntry,
} from './cache/ContextMillResourceCache'
import type { OmnibusSkillsCache } from './cache/OmnibusSkillsCache'
import type { RedisLike } from './cache/RedisCache'
import {
    contextMillManifestEntries,
    contextMillRevalidationDurationSeconds,
    contextMillRevalidationsTotal,
} from './metrics'

export type ContextMillRevalidationSource = 'warmup' | 'initialize' | 'discover'

export const REVALIDATE_INTERVAL_MS = 30_000
export const REVALIDATE_DEADLINE_MS = 2_000

// A skill (`posthog://skills/<category>/…`) is in `skills` and its category, so clients can keep one category.
function resourceGroups(uri: string): string[] {
    if (uri.startsWith('ui://')) {
        return ['apps']
    }
    const [kind = '', category] = uri.replace(/^posthog:\/\//, '').split('/')
    return kind === 'skills' && category ? [kind, category] : [kind]
}

async function waitAtMost(work: Promise<void>, ms: number): Promise<void> {
    if (ms <= 0) {
        return
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    try {
        await Promise.race([work, new Promise<void>((resolve) => (timer = setTimeout(resolve, ms)))])
    } finally {
        clearTimeout(timer)
    }
}

export class ResourceCatalog {
    private readonly env: Env
    private readonly contextMillCache: ContextMillResourceCache

    private resources: Resource[] = []
    private prompts: Prompt[] = []
    private promptsByName = new Map<string, GetPromptResult>()
    private uiAppResources: Resource[] = []
    private uiAppReadEntries = new Map<string, TextResourceContents>()
    private allResources: Resource[] = []
    private contextMillEntriesByUri = new Map<string, SlimManifestEntry>()
    private revalidatedAt = 0
    private revalidation: Promise<void> | undefined
    private revalidationStartedAt = 0

    constructor(env: Env, redis: RedisLike, omnibusSkills?: OmnibusSkillsCache) {
        this.env = env
        const localUrl = this.contextMillLocalUrl()
        this.contextMillCache = new ContextMillResourceCache(redis, {
            ...(localUrl ? { localUrl } : {}),
            ...(omnibusSkills ? { omnibusSkills } : {}),
        })
    }

    get contextMillEntries(): readonly SlimManifestEntry[] {
        return Array.from(this.contextMillEntriesByUri.values())
    }

    // Every handshake calls this, so a pod reads and parses the shared manifest at most once per interval.
    // One refresh at a time keeps a stalled upstream download from multiplying, and a handshake waits for it
    // only until the deadline after it started, then serves the resources the pod already has.
    async revalidateContextMillResources(source: ContextMillRevalidationSource): Promise<void> {
        if (Date.now() - this.revalidatedAt < REVALIDATE_INTERVAL_MS) {
            return
        }
        if (!this.revalidation) {
            this.revalidationStartedAt = Date.now()
            this.revalidation = this.revalidate(source).finally(() => {
                this.revalidation = undefined
            })
        }
        await waitAtMost(this.revalidation, this.revalidationStartedAt + REVALIDATE_DEADLINE_MS - Date.now())
    }

    private async revalidate(source: ContextMillRevalidationSource): Promise<void> {
        const stop = contextMillRevalidationDurationSeconds.startTimer({ source })
        try {
            const result = await this.refreshContextMill()
            this.revalidatedAt = Date.now()
            contextMillRevalidationsTotal.inc({ source, status: 'success', result })
            stop({ source, status: 'success' })
        } catch (error) {
            // A pod with resources keeps serving them, so it waits out the interval before retrying.
            if (this.contextMillEntriesByUri.size > 0) {
                this.revalidatedAt = Date.now()
            }
            contextMillRevalidationsTotal.inc({ source, status: 'error', result: 'error' })
            stop({ source, status: 'error' })
            console.error('[ResourceCatalog] Failed to revalidate context-mill resources:', error)
        }
    }

    async warmup(): Promise<void> {
        await Promise.all([this.warmupResources(), this.warmupUiApps()])
        this.allResources = [...this.resources, ...this.uiAppResources]
    }

    getResourcesList(groups?: readonly string[]): ListResourcesResult {
        if (!groups) {
            return { resources: this.allResources }
        }
        return {
            resources: this.allResources.filter((resource) =>
                resourceGroups(resource.uri).some((group) => groups.includes(group))
            ),
        }
    }

    async readResource(params: Record<string, unknown> | undefined): Promise<ReadResourceResult> {
        const uri = (params?.uri as string) ?? ''
        const uiEntry = this.uiAppReadEntries.get(uri)
        if (uiEntry) {
            return {
                contents: [
                    {
                        uri: uiEntry.uri,
                        mimeType: uiEntry.mimeType,
                        text: uiEntry.text,
                        ...(uiEntry._meta ? { _meta: uiEntry._meta } : {}),
                    },
                ],
            }
        }

        const slimEntry = this.contextMillEntriesByUri.get(uri)
        if (!slimEntry) {
            return { contents: [] }
        }
        const body = await this.contextMillCache.readBody(uri)
        if (!body) {
            // Body has aged out (resource removed upstream + TTL elapsed) or
            // was evicted. Ack the removal and let the slim manifest catch up
            // on the next natural refresh; the client's context window has
            // already cached what it needs from the prior resources/list.
            return { contents: [] }
        }
        return {
            contents: [
                {
                    uri: slimEntry.uri,
                    mimeType: body.mimeType,
                    text: body.text,
                },
            ],
        }
    }

    getPromptsList(): ListPromptsResult {
        return { prompts: this.prompts }
    }

    getPrompt(params: Record<string, unknown> | undefined): GetPromptResult {
        const name = (params?.name as string) ?? ''
        const entry = this.promptsByName.get(name)
        if (!entry) {
            return { messages: [] }
        }
        return { messages: entry.messages }
    }

    private async refreshContextMill(): Promise<ContextMillCacheResult> {
        const { manifest: slim, result } = await this.contextMillCache.loadOrRefresh()

        const nextEntriesByUri = new Map<string, SlimManifestEntry>()
        const nextResources: Resource[] = []
        for (const entry of slim.entries) {
            nextEntriesByUri.set(entry.uri, entry)
            if (entry.alias) {
                continue
            }
            nextResources.push({
                name: entry.name,
                uri: entry.uri,
                mimeType: entry.mimeType,
                description: entry.description,
            })
        }
        this.contextMillEntriesByUri = nextEntriesByUri
        this.resources = nextResources
        this.allResources = [...this.resources, ...this.uiAppResources]
        contextMillManifestEntries.set(slim.entries.length)
        return result
    }

    private contextMillLocalUrl(): string | undefined {
        const localUrlRaw = this.env.POSTHOG_MCP_LOCAL_SKILLS_URL
        return localUrlRaw && localUrlRaw.trim() !== '' ? localUrlRaw : undefined
    }

    private async warmupResources(): Promise<void> {
        await this.revalidateContextMillResources('warmup')

        try {
            const manifestPrompts = await getPromptsFromManifest()
            for (const prompt of manifestPrompts) {
                this.prompts.push({
                    name: prompt.name,
                    title: prompt.title,
                    description: prompt.description,
                })
                this.promptsByName.set(prompt.name, { messages: prompt.messages as GetPromptResult['messages'] })
            }
        } catch (error) {
            console.error('[ResourceCatalog] Failed to pre-load prompts:', error)
        }
    }

    private async warmupUiApps(): Promise<void> {
        const baseUrl = this.env.MCP_APPS_BASE_URL
        if (!baseUrl) {
            return
        }

        const analyticsBaseUrl = this.env.POSTHOG_MCP_APPS_ANALYTICS_BASE_URL

        for (const app of UI_APPS) {
            const html = buildAppStubHtml(app.appDir, baseUrl)
            const meta = buildUiAppResourceMeta(baseUrl, analyticsBaseUrl, app.resourceDomains, {
                clipboardWrite: app.clipboardWrite,
                preferredDisplayMode: app.preferredDisplayMode,
            })

            // `_meta` goes on the list entry too, because a host that builds the iframe CSP
            // from `resources/list` alone never sees the metadata on the read entry.
            this.uiAppResources.push({
                name: app.name,
                uri: app.uri,
                mimeType: RESOURCE_MIME_TYPE,
                description: app.description,
                _meta: meta,
            })
            this.uiAppReadEntries.set(app.uri, {
                uri: app.uri,
                mimeType: RESOURCE_MIME_TYPE,
                text: html,
                _meta: meta,
            })
        }
    }
}
