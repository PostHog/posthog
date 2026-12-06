import { Card, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { firstLine } from './spaceErrors'
import { inboxSpaceUrl } from './spaceUrls'

export interface SpaceListRowProps {
    space: SpaceApi
}

function formatCount(count: number, singular: string, plural: string): string {
    return `${count} ${count === 1 ? singular : plural}`
}

export function SpaceListRow({ space }: SpaceListRowProps): JSX.Element {
    const summaryLine = firstLine(space.description)
    const { open_reports: openReports, scouts, open_specs: openSpecs } = space.counts

    return (
        <Card size="sm" className="p-0">
            <LinkPrimitive
                to={inboxSpaceUrl(space.id)}
                className="flex min-w-0 flex-col gap-1.5 px-4 py-3 text-card-foreground no-underline transition-colors hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring @min-[36rem]/spaces-list:flex-row @min-[36rem]/spaces-list:items-center @min-[36rem]/spaces-list:justify-between @min-[36rem]/spaces-list:gap-4"
                data-attr="inbox-space-row"
            >
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <Text size="sm" weight="medium" render={<span />} className="truncate text-card-foreground">
                        {space.name}
                    </Text>
                    {summaryLine && (
                        <Text size="xs" variant="muted" render={<span />} className="truncate">
                            {summaryLine}
                        </Text>
                    )}
                </div>
                <div
                    className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground tabular-nums"
                    data-attr="inbox-space-row-counts"
                >
                    <span>{formatCount(openReports, 'open report', 'open reports')}</span>
                    <span aria-hidden>·</span>
                    <span>{formatCount(scouts, 'scout', 'scouts')}</span>
                    <span aria-hidden>·</span>
                    <span>{formatCount(openSpecs, 'open spec', 'open specs')}</span>
                </div>
            </LinkPrimitive>
        </Card>
    )
}
