import { Button, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'

import type { AEOHeadToHeadApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { topicLabel } from './aiVisibilityFilters'
import { AiVisibilityLabelledChip } from './AiVisibilityLabelledChip'
import { AiVisibilityTable } from './AiVisibilityTable'
import { ContentAutopilotRankedBrandList } from './ContentAutopilotRankedBrandList'
import { type HeadToHeadTopicRow, MIN_TOPIC_SHARED_ANSWERS, headToHeadTopics } from './headToHead'
import { positionLabel } from './promptReport'

/** One competitor's head-to-head, as the expanded row of the rankings' brands table: per topic, both brands in
 *  the order the shared answers name them. */
const FROM_MD = 'hidden @md/ai-visibility-table:table-cell'

export const ContentAutopilotHeadToHead = ({
    headToHead,
    ownName,
    name,
    domain,
    onOpenTopic,
}: {
    headToHead: AEOHeadToHeadApi
    ownName: string
    name: string
    domain: string
    onOpenTopic: (topic: string) => void
}): JSX.Element => {
    const { rows, hidden } = headToHeadTopics(headToHead)
    const ranking = (row: HeadToHeadTopicRow): JSX.Element => (
        <ContentAutopilotRankedBrandList
            items={row.order.map(({ side, place }) => ({
                key: side,
                name: side === 'own' ? ownName : name,
                domain: side === 'own' ? null : domain,
                detail: <span className="tabular-nums">{positionLabel(place)}</span>,
            }))}
        />
    )
    return (
        <div className="flex flex-col gap-2 py-1" data-attr="content-autopilot-head-to-head">
            <div className="flex flex-wrap items-center gap-1">
                <AiVisibilityLabelledChip label="Shared answers">
                    {humanFriendlyNumber(headToHead.shared_answers)}
                </AiVisibilityLabelledChip>
                {hidden > 0 ? (
                    <Tooltip>
                        <TooltipTrigger render={<span tabIndex={0} className="inline-flex" />}>
                            <AiVisibilityLabelledChip label="Hidden topics">{hidden}</AiVisibilityLabelledChip>
                        </TooltipTrigger>
                        <TooltipContent>
                            Topics with fewer than {MIN_TOPIC_SHARED_ANSWERS} shared answers are hidden
                        </TooltipContent>
                    </Tooltip>
                ) : null}
            </div>
            <AiVisibilityTable<HeadToHeadTopicRow>
                size="small"
                embedded
                dataSource={rows}
                rowKey="topic"
                emptyState="No topic with enough shared answers"
                columns={[
                    {
                        title: 'Topic',
                        key: 'topic',
                        tooltip: `Shared answers name both you and ${name}.`,
                        className: 'w-full max-w-0 @md/ai-visibility-table:w-1/2 @md/ai-visibility-table:max-w-none',
                        render: (_, row) => (
                            <div className="flex flex-col items-start gap-1">
                                <Button
                                    variant="link-foreground"
                                    size="sm"
                                    left
                                    onClick={() => onOpenTopic(row.topic)}
                                    // Not the cell's direct child, so quill's cell rule doesn't pull it into line.
                                    className="-ms-2 h-auto max-w-full min-w-0 shrink py-1"
                                    data-attr="content-autopilot-head-to-head-topic"
                                >
                                    <span className="text-left break-words whitespace-normal">
                                        {topicLabel(row.topic)}
                                    </span>
                                </Button>
                                <span className="text-xs text-muted-foreground">
                                    {pluralize(row.shared_answers, 'shared answer')}
                                </span>
                                {/* Under the topic on a narrow table, where a column beside it has no room. */}
                                <div className="w-full pt-1 @md/ai-visibility-table:hidden">{ranking(row)}</div>
                            </div>
                        ),
                    },
                    {
                        title: 'First mention',
                        key: 'order',
                        tooltip: 'Average place among the ranked brands in the shared answers. Lower is better.',
                        className: `w-1/2 ${FROM_MD}`,
                        render: (_, row) => ranking(row),
                    },
                ]}
            />
        </div>
    )
}
