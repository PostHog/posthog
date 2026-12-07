import { urls } from 'scenes/urls'

import type { HogContextSourceApi, SourceCandidateApi } from './generated/api.schemas'

export type Source = Omit<SourceCandidateApi, 'detail'> & Partial<Pick<SourceCandidateApi, 'detail'>>

export function sourceMatches(
    watches: HogContextSourceApi[],
    source: Source
): { linked?: HogContextSourceApi; reference?: HogContextSourceApi } {
    if (source.connection === 'github' && source.kind === 'repository') {
        const matches = watches.filter(
            (watch) => watch.connection === 'github' && watch.key.toLowerCase() === source.key.toLowerCase()
        )
        return {
            linked: matches.find((w) => w.kind === 'repository'),
            reference: matches.find((w) => w.kind === 'resource'),
        }
    }
    return {
        linked: watches.find(
            (w) => w.connection === source.connection && w.kind === source.kind && w.key === source.key
        ),
    }
}

const kindLabels: Record<string, string> = {
    topic: 'Hog',
    flag: 'Feature flag',
    repository: 'Repository',
    resource: 'Repository',
    event: 'Event',
    action: 'Action',
}

const serviceLabels: Record<string, string> = {
    posthog: 'PostHog',
    github: 'GitHub',
    topic: 'Hogs',
    slack: 'Slack',
    linear: 'Linear',
    gitlab: 'GitLab',
    jira: 'Jira',
}

export function sourceKindLabel(source: Pick<Source, 'kind'>): string {
    return kindLabels[source.kind] ?? source.kind.charAt(0).toUpperCase() + source.kind.slice(1)
}

export function sourceServiceLabel(source: Pick<Source, 'connection'>): string {
    return serviceLabels[source.connection] ?? source.connection
}

const ENTITY_PATHS: Record<string, string> = {
    dashboard: 'dashboard',
    insight: 'insights',
    flag: 'feature_flags',
    experiment: 'experiments',
    cohort: 'cohorts',
    survey: 'surveys',
    notebook: 'notebooks',
    action: 'data-management/actions',
    event: 'data-management/events',
}

export function sourceTarget(
    watch: Pick<HogContextSourceApi, 'connection' | 'kind' | 'key'>,
    project: number
): { to: string; external: boolean } | null {
    if (watch.connection === 'github') {
        return { to: 'https://github.com/' + watch.key.split('/').map(encodeURIComponent).join('/'), external: true }
    }
    if (watch.connection === 'posthog' && ENTITY_PATHS[watch.kind]) {
        return {
            to: '/project/' + project + '/' + ENTITY_PATHS[watch.kind] + '/' + encodeURIComponent(watch.key),
            external: false,
        }
    }
    if (watch.connection === 'topic') {
        return { to: urls.hogsHog(watch.key), external: false }
    }
    return null
}
