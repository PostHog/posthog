import { Badge, Button, Separator, Text } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { type SpaceSpecDetailApi, SpaceSpecProposerKindEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { useInboxReportDetailUrl } from '../../inbox/utils/inboxReportUrls'
import { SpaceMarkdown } from '../components/SpaceMarkdown'
import { spaceUserDisplayName } from '../spaceErrors'
import { formatReportStatusLabel } from './specUtils'

export interface SpaceSpecDrawerDetailProps {
    detail: SpaceSpecDetailApi
}

export function SpaceSpecDrawerDetail({ detail }: SpaceSpecDrawerDetailProps): JSX.Element {
    const reportUrl = useInboxReportDetailUrl()

    return (
        <>
            <dl
                className="m-0 grid grid-cols-1 gap-y-2.5 text-xs @min-[24rem]/spec-drawer:grid-cols-[7.5rem_1fr] @min-[24rem]/spec-drawer:gap-x-3"
                data-attr="inbox-space-spec-properties"
            >
                <dt className="text-muted-foreground">Owner</dt>
                <dd className="m-0 min-w-0 break-words [overflow-wrap:anywhere] text-foreground">
                    {detail.owner ? spaceUserDisplayName(detail.owner) : 'Unassigned'}
                </dd>

                <dt className="text-muted-foreground">Proposed by</dt>
                <dd className="m-0 flex min-w-0 flex-wrap items-center gap-1.5 text-foreground">
                    {detail.proposed_by.kind === SpaceSpecProposerKindEnumApi.Scout && (
                        <Badge variant="default">Scout</Badge>
                    )}
                    <span className="min-w-0 truncate">{detail.proposed_by.name}</span>
                </dd>

                <dt className="text-muted-foreground">Created</dt>
                <dd className="m-0 min-w-0 text-foreground" translate="no">
                    <TZLabel time={detail.created_at} />
                </dd>

                <dt className="text-muted-foreground">Evidence</dt>
                <dd className="m-0 min-w-0">
                    {detail.evidence.length === 0 ? (
                        <Text size="xs" variant="muted" render={<span />}>
                            No reports cited
                        </Text>
                    ) : (
                        <ul
                            className="m-0 flex list-none flex-col gap-1.5 p-0"
                            data-attr="inbox-space-spec-evidence-list"
                        >
                            {detail.evidence.map((item) => (
                                <li key={item.report_id} className="flex min-w-0 flex-wrap items-center gap-1.5">
                                    <Button
                                        variant="link-foreground"
                                        size="inline"
                                        nativeButton={false}
                                        render={<LinkPrimitive to={reportUrl(item.report_id)} />}
                                        className="max-w-full truncate text-left text-xs font-medium"
                                        data-attr="inbox-space-spec-evidence-link"
                                    >
                                        {item.title || 'Untitled report'}
                                    </Button>
                                    <Badge variant="default">{formatReportStatusLabel(item.status)}</Badge>
                                </li>
                            ))}
                        </ul>
                    )}
                </dd>
            </dl>

            <Separator />

            <div data-attr="inbox-space-spec-body">
                {detail.body_markdown.trim().length > 0 ? (
                    <SpaceMarkdown markdown={detail.body_markdown} className="[&>:first-child]:mt-0" />
                ) : (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        No body written yet. Open as notebook to write this spec.
                    </Text>
                )}
            </div>
        </>
    )
}
