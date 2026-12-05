import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Item,
    ItemContent,
    ItemGroup,
    Text,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import type { SpaceMemoryEntryApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceMarkdown } from '../components/SpaceMarkdown'
import { formatMemoryKey, formatScoutName } from './spaceContextUtils'

export interface SpaceMemoryEntryListProps {
    entries: SpaceMemoryEntryApi[]
    hasMore: boolean
    loadedTotalCount: number
    totalCount: number
    loadingMore: boolean
    loadMoreError: string | null
    onLoadMore: () => void
    listDataAttr: string
    loadMoreDataAttr: string
}

export function SpaceMemoryEntryList({
    entries,
    hasMore,
    loadedTotalCount,
    totalCount,
    loadingMore,
    loadMoreError,
    onLoadMore,
    listDataAttr,
    loadMoreDataAttr,
}: SpaceMemoryEntryListProps): JSX.Element {
    return (
        <div className="flex flex-col gap-3">
            <ItemGroup combined data-attr={listDataAttr}>
                {entries.map((entry) => {
                    const scoutName = formatScoutName(entry.scout_name)
                    return (
                        <Item key={entry.key} variant="outline" className="items-start">
                            <ItemContent className="min-w-0 max-w-full gap-2">
                                <div className="flex min-w-0 max-w-full flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                                    <Text
                                        size="xs"
                                        weight="medium"
                                        render={
                                            <span className="min-w-0 max-w-full break-words [overflow-wrap:anywhere] font-mono text-foreground" />
                                        }
                                    >
                                        {formatMemoryKey(entry.key, entry.kind)}
                                    </Text>
                                    <div className="flex min-w-0 max-w-full items-center gap-x-1.5 text-xs text-muted-foreground">
                                        <span className="min-w-0 truncate" title={scoutName}>
                                            {scoutName}
                                        </span>
                                        <span className="shrink-0" aria-hidden>
                                            ·
                                        </span>
                                        <TZLabel
                                            time={entry.updated_at}
                                            className="shrink-0 text-xs text-muted-foreground tabular-nums"
                                        />
                                    </div>
                                </div>
                                <SpaceMarkdown
                                    markdown={entry.content}
                                    lowKeyHeadings
                                    className="text-xs leading-relaxed"
                                />
                            </ItemContent>
                        </Item>
                    )
                })}
            </ItemGroup>

            {loadMoreError && (
                <Callout tone="destructive" role="alert" data-attr="inbox-space-context-memory-load-more-error">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>{loadMoreError}</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button variant="outline" loading={loadingMore} onClick={onLoadMore}>
                            Try again
                        </Button>
                    </CalloutActions>
                </Callout>
            )}

            {hasMore && (
                <div className="flex flex-wrap items-center justify-between gap-2">
                    <Text size="xs" variant="muted" render={<p className="m-0 tabular-nums" />}>
                        <span>Showing </span>
                        <span>{loadedTotalCount}</span>
                        <span> of </span>
                        <span>{totalCount}</span>
                        <span> memory entries</span>
                    </Text>
                    <Button variant="outline" loading={loadingMore} onClick={onLoadMore} data-attr={loadMoreDataAttr}>
                        Load more
                    </Button>
                </div>
            )}
        </div>
    )
}
