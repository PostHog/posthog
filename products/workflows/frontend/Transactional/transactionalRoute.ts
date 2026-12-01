import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import type { MessagingNavTabKey } from '../messagingTabs'

export type TransactionalTab = 'transactional' | 'log' | 'metrics'
export type TransactionalRoute = MessagingNavTabKey | TransactionalTab | 'webhooks' | 'new'

export function transactionalRouteFor(pathname: string): TransactionalRoute | null {
    const match = removeProjectIdIfPresent(pathname).match(/^\/transactional(?:\/([^/]+))?\/?$/)
    if (!match) {
        return null
    }
    return (match[1] ?? 'transactional') as TransactionalRoute
}
