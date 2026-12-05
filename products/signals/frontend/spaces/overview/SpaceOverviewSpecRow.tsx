import { IconArrowRight } from '@posthog/icons'
import { Badge, Card, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

import type { SpaceId } from '../spaceTypes'
import { inboxSpaceSpecUrl } from '../spaceUrls'
import { captureSpaceOverviewItemOpened } from './overviewAnalytics'
import { formatEvidenceCountLabel, formatSpecProposerLabel } from './overviewHelpers'

export interface SpaceOverviewSpecRowProps {
    spaceId: SpaceId
    spec: SpaceSpecApi
}

export function SpaceOverviewSpecRow({ spaceId, spec }: SpaceOverviewSpecRowProps): JSX.Element {
    const proposerLabel = formatSpecProposerLabel(spec)

    return (
        <Card size="sm" className="p-0">
            <LinkPrimitive
                to={inboxSpaceSpecUrl(spaceId, spec.id)}
                onClick={() => captureSpaceOverviewItemOpened(spaceId, 'needs_you_spec')}
                className="flex min-w-0 items-center justify-between gap-3 px-4 py-3 text-card-foreground no-underline transition-colors hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                data-attr="inbox-space-overview-needs-you-spec"
            >
                <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex min-w-0 items-center gap-2">
                        <Badge variant="info" className="shrink-0">
                            Proposed spec
                        </Badge>
                        <Text
                            size="sm"
                            weight="medium"
                            render={<span className="min-w-0 truncate text-card-foreground" />}
                        >
                            {spec.title}
                        </Text>
                    </div>
                    <Text
                        size="xs"
                        variant="muted"
                        render={<div className="m-0 flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5" />}
                    >
                        <span className="min-w-0 max-w-full truncate" data-attr="inbox-space-overview-spec-proposer">
                            {proposerLabel}
                        </span>
                        {spec.evidence_count > 0 && (
                            <>
                                <span aria-hidden>·</span>
                                <span className="tabular-nums">{formatEvidenceCountLabel(spec.evidence_count)}</span>
                            </>
                        )}
                        <span aria-hidden>·</span>
                        <span className="inline-flex items-center gap-1 whitespace-nowrap">
                            <span>Updated</span>
                            <TZLabel time={spec.updated_at} />
                        </span>
                    </Text>
                </div>
                <IconArrowRight className="size-4 shrink-0 text-muted-foreground" aria-hidden />
            </LinkPrimitive>
        </Card>
    )
}
