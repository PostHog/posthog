import { Button, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'

import type { AEOHeadToHeadApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { topicLabel } from './aiVisibilityFilters'
import { AiVisibilityLabelledChip } from './AiVisibilityLabelledChip'
import { AiVisibilityTable } from './AiVisibilityTable'
import { AiVisibilityTag } from './AiVisibilityTag'
import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'
import { type HeadToHeadTopicRow, MIN_TOPIC_SHARED_ANSWERS, headToHeadTopics } from './headToHead'
import { formatShare } from './shares'

const FROM_MD = 'hidden @md/ai-visibility-table:table-cell'

/** One competitor's head-to-head, as the expanded row of the rankings' brands table. */
export const ContentAutopilotHeadToHead = ({
    headToHead,
    name,
    onOpenTopic,
}: {
    headToHead: AEOHeadToHeadApi
    name: string
    onOpenTopic: (topic: string) => void
}): JSX.Element => {
    const { rows, hidden } = headToHeadTopics(headToHead)
    return (
        <div className="flex flex-col gap-2 py-1" data-attr="content-autopilot-head-to-head">
            <div className="flex flex-wrap items-center gap-1">
                <AiVisibilityLabelledChip label="Shared answers">
                    {humanFriendlyNumber(headToHead.shared_answers)}
                </AiVisibilityLabelledChip>
                <AiVisibilityLabelledChip label="You first">
                    {formatShare(headToHead.own_first_share)}
                </AiVisibilityLabelledChip>
                <AiVisibilityLabelledChip label={`${name} first`}>
                    {formatShare(headToHead.rival_first / headToHead.shared_answers)}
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
                        className: 'w-full max-w-0',
                        render: (_, row) => (
                            <Button
                                variant="link-foreground"
                                size="sm"
                                left
                                onClick={() => onOpenTopic(row.topic)}
                                // Not the cell's direct child, so quill's cell rule doesn't pull it into line.
                                className="-ms-2 h-auto max-w-full min-w-0 shrink py-1"
                                data-attr="content-autopilot-head-to-head-topic"
                            >
                                <span className="text-left break-words whitespace-normal">{topicLabel(row.topic)}</span>
                            </Button>
                        ),
                    },
                    {
                        title: 'Leads',
                        key: 'leader',
                        className: FROM_MD,
                        render: (_, row) =>
                            row.leader === 'even' ? (
                                <span className="text-muted-foreground">Even</span>
                            ) : (
                                <AiVisibilityTag type={row.leader === 'own' ? 'success' : 'default'}>
                                    {row.leader === 'own' ? 'You' : name}
                                </AiVisibilityTag>
                            ),
                    },
                    {
                        title: 'Shared',
                        key: 'shared_answers',
                        align: 'right',
                        tooltip: `Answers that name both you and ${name}. Topics under ${MIN_TOPIC_SHARED_ANSWERS} are hidden.`,
                        render: (_, row) => (
                            <span className="tabular-nums">{humanFriendlyNumber(row.shared_answers)}</span>
                        ),
                    },
                    {
                        title: 'You first',
                        key: 'own_first_share',
                        align: 'right',
                        tooltip: `Share of the shared answers that name you before ${name}.`,
                        render: (_, row) => (
                            <ContentAutopilotRateBar
                                rate={row.own_first_share}
                                tooltip={`You first in ${humanFriendlyNumber(row.own_first)} of ${pluralize(row.shared_answers, 'shared answer')}`}
                            />
                        ),
                    },
                ]}
            />
        </div>
    )
}
