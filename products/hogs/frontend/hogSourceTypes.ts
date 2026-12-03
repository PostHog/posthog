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
