export interface Source {
    connection: string
    kind: string
    key: string
    label: string
    detail?: string
}

export interface Watch extends Source {
    id: string
}

export function sourceMatches(watches: Watch[], source: Source): { linked?: Watch; reference?: Watch } {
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
