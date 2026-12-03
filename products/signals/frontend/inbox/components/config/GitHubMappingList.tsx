import type { ReactNode } from 'react'

import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { PaginationControl, type PaginationManual, usePagination } from 'lib/lemon-ui/PaginationControl'

export function GitHubMappingList<T>({
    items,
    noun,
    renderRow,
    loading,
    retry,
    emptyMessage,
    notice,
    paginationOptions,
    children,
}: {
    items: T[]
    noun: 'team' | 'member'
    renderRow: (item: T) => JSX.Element
    loading: boolean
    retry?: () => void
    emptyMessage: ReactNode
    paginationOptions?: PaginationManual
    notice?: ReactNode
    children?: ReactNode
}): JSX.Element {
    const pagination = usePagination(items, paginationOptions ?? { pageSize: 10, useUrl: false })
    if (loading) {
        return <LemonSkeleton className="h-8 w-full rounded" />
    }
    if (retry) {
        return (
            <div className="flex flex-wrap items-center gap-2">
                <p className="m-0 text-xs text-secondary">
                    Couldn't load GitHub {noun === 'team' ? 'team role' : noun} mappings.
                </p>
                <LemonButton size="xsmall" type="secondary" onClick={retry}>
                    Try again
                </LemonButton>
            </div>
        )
    }

    return (
        <>
            {notice}
            {pagination.dataSourcePage.map(renderRow)}
            {items.length === 0 && <p className="m-0 text-xs text-secondary">{emptyMessage}</p>}
            <PaginationControl {...pagination} nouns={[noun, `${noun}s`]} />
            {children}
        </>
    )
}
