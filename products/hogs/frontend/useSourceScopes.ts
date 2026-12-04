import { useCallback } from 'react'

import api from 'lib/api'

import { replicaUrl } from './replica'
import { type HogsResource, useHogsResource } from './useHogsResource'

export interface SourceScope {
    key: string
    title: string
    connection: string
    installation?: string
}

export const fixedScopes: SourceScope[] = [
    { key: 'posthog', title: 'PostHog', connection: 'posthog' },
    { key: 'github', title: 'GitHub', connection: 'github' },
]

export const hogsScope: SourceScope = { key: 'topic', title: 'Hogs', connection: 'topic' }

export function useSourceScopes(project: number): HogsResource<SourceScope[]> {
    const base = replicaUrl(project) + '/sources'
    return useHogsResource(
        useCallback(
            async (signal: AbortSignal): Promise<SourceScope[]> => {
                const [providers, servers] = await Promise.all([
                    api.get<{ id: number; name: string; provider: string }[]>(base + '/providers/', { signal }),
                    api.get<{ host: string; name: string; installation_id: string }[]>(base + '/servers/', { signal }),
                ])
                return [
                    ...providers.map((p) => ({ key: 'providers/' + p.id, title: p.name, connection: p.provider })),
                    ...servers.map((s) => ({
                        key: 'servers/' + s.host,
                        title: s.name,
                        connection: 'app',
                        installation: s.installation_id,
                    })),
                ]
            },
            [base]
        )
    )
}
