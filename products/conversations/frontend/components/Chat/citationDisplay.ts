import { urls } from 'scenes/urls'

import type { AITriageSource } from '../../types'

/** How an AI note shows one of its citations: a readable title, and where it links when it can. */
export function citationDisplay(
    ref: string,
    sources: AITriageSource[]
): { title: string; to?: string; external?: boolean } {
    const source = sources.find((item) => item.ref === ref)
    if (source?.source_id) {
        return { title: source.title || ref, to: urls.businessKnowledgeSource(source.source_id) }
    }
    if (source?.url) {
        return { title: source.title || ref, to: source.url, external: true }
    }
    if (ref.startsWith('https://') || ref.startsWith('http://')) {
        try {
            const parsed = new URL(ref)
            return { title: `${parsed.host}${parsed.pathname}`.replace(/\/$/, '') || ref, to: ref, external: true }
        } catch {
            return { title: ref }
        }
    }
    // A non-URL ref that no source resolved is a knowledge chunk id; the raw UUID is noise.
    return { title: source?.title || 'Knowledge source' }
}
