import { useActions, useValues } from 'kea'

import { Button, Dialog, DialogBody, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@posthog/quill'

import type { LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { dateFilterToText } from 'lib/utils/dateFilters'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'

import type {
    AEOPromptSetTopicBrandPromptsApi,
    AEOTopicBrandPromptApi,
} from 'products/web_analytics/frontend/generated/api.schemas'

import { AiVisibilityBanner } from './AiVisibilityBanner'
import { topicLabel } from './aiVisibilityFilters'
import { AiVisibilityLabelledChip } from './AiVisibilityLabelledChip'
import { AiVisibilityTable } from './AiVisibilityTable'
import { ContentAutopilotLabelledRateBar } from './ContentAutopilotLabelledRateBar'
import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'
import { contentAutopilotTopicBrandModalLogic } from './contentAutopilotTopicBrandModalLogic'
import { positionLabel } from './promptReport'
import { segmentPrompts } from './utils'

const FROM_MD = 'hidden @md/ai-visibility-table:table-cell'

const Place = ({ place }: { place: number | null }): JSX.Element => (
    <span className={place === null ? 'text-muted-foreground' : 'tabular-nums'}>
        {place === null ? '-' : positionLabel(place)}
    </span>
)

const rate = (part: number, whole: number): number | null => (whole > 0 ? part / whole : null)

const Chips = ({ detail, brandName }: { detail: AEOPromptSetTopicBrandPromptsApi; brandName: string }): JSX.Element => {
    const answers = detail.prompts.reduce((sum, prompt) => sum + prompt.answers, 0)
    const sum = (pick: (prompt: AEOTopicBrandPromptApi) => number): number =>
        detail.prompts.reduce((total, prompt) => total + pick(prompt), 0)
    const counts = (
        <div className="flex flex-wrap items-center gap-1">
            <AiVisibilityLabelledChip label="Prompts">
                {humanFriendlyNumber(detail.prompts.length)}
            </AiVisibilityLabelledChip>
            <AiVisibilityLabelledChip label="Answers">{humanFriendlyNumber(answers)}</AiVisibilityLabelledChip>
        </div>
    )
    return (
        <div className="flex flex-col gap-2">
            {counts}
            <ContentAutopilotLabelledRateBar
                label="Your visibility"
                rate={rate(
                    sum((prompt) => prompt.target_answers_mentioning),
                    answers
                )}
                tooltip={`Of ${pluralize(answers, 'answer')} to these prompts`}
            />
            {detail.is_target ? null : (
                <ContentAutopilotLabelledRateBar
                    label={`${brandName} visibility`}
                    rate={rate(
                        sum((prompt) => prompt.brand_answers_mentioning),
                        answers
                    )}
                    tooltip={`Of ${pluralize(answers, 'answer')} to these prompts`}
                />
            )}
        </div>
    )
}

/** The prompts behind one cell of the rankings' topic matrix: your brand next to that brand, prompt by prompt. */
export const ContentAutopilotTopicBrandModal = (): JSX.Element => {
    const { lookup, topicBrandPrompts, topicBrandPromptsLoading, topicBrandFailed } = useValues(
        contentAutopilotTopicBrandModalLogic
    )
    const { closeTopicBrand, loadTopicBrandPrompts, openTopicBrandPrompt } = useActions(
        contentAutopilotTopicBrandModalLogic
    )
    const detail = topicBrandPrompts
    const isTarget = detail?.is_target ?? false
    const brandName = lookup?.label ?? ''

    const columns: LemonTableColumns<AEOTopicBrandPromptApi> = [
        {
            title: 'Prompt',
            key: 'prompt',
            className: 'w-full max-w-0',
            render: (_, prompt) => (
                <Button
                    variant="link-foreground"
                    size="sm"
                    left
                    onClick={() => openTopicBrandPrompt(prompt.prompt_id)}
                    // Not the cell's direct child, so quill's cell rule doesn't pull it into line.
                    className="-ms-2 max-w-full min-w-0 shrink"
                    title={prompt.prompt}
                    data-attr="content-autopilot-topic-brand-prompt"
                >
                    <span className="truncate">{prompt.prompt}</span>
                </Button>
            ),
        },
        {
            title: 'Answers',
            key: 'answers',
            align: 'right',
            className: FROM_MD,
            sorter: (a, b) => a.answers - b.answers,
            render: (_, prompt) => <span className="tabular-nums">{humanFriendlyNumber(prompt.answers)}</span>,
        },
        {
            title: 'Your visibility',
            key: 'target_visibility',
            align: 'right',
            sorter: (a, b) => (a.target_visibility ?? -1) - (b.target_visibility ?? -1),
            render: (_, prompt) => (
                <ContentAutopilotRateBar
                    rate={prompt.target_visibility}
                    tooltip={`Visible in ${humanFriendlyNumber(prompt.target_answers_mentioning)} of ${pluralize(prompt.answers, 'answer')}`}
                />
            ),
        },
        {
            title: 'Your first mention',
            key: 'target_average_place',
            align: 'right',
            className: FROM_MD,
            render: (_, prompt) => <Place place={prompt.target_average_place} />,
        },
        ...(isTarget
            ? []
            : ([
                  {
                      title: `${brandName} visibility`,
                      key: 'brand_visibility',
                      align: 'right',
                      sorter: (a, b) => (a.brand_visibility ?? -1) - (b.brand_visibility ?? -1),
                      render: (_, prompt) => (
                          <ContentAutopilotRateBar
                              rate={prompt.brand_visibility}
                              tooltip={`Visible in ${humanFriendlyNumber(prompt.brand_answers_mentioning)} of ${pluralize(prompt.answers, 'answer')}`}
                          />
                      ),
                  },
                  {
                      title: `${brandName} first mention`,
                      key: 'brand_average_place',
                      align: 'right',
                      className: FROM_MD,
                      render: (_, prompt) => <Place place={prompt.brand_average_place} />,
                  },
              ] as LemonTableColumns<AEOTopicBrandPromptApi>)),
    ]

    return (
        <Dialog open={!!lookup} onOpenChange={(next) => !next && closeTopicBrand()}>
            <DialogContent size="wide">
                <DialogHeader>
                    <DialogTitle>
                        {lookup ? `${isTarget ? 'Your brand' : brandName} in ${topicLabel(lookup.topic)}` : ''}
                    </DialogTitle>
                    {lookup ? (
                        <DialogDescription>
                            {`${dateFilterToText(lookup.dateFrom, lookup.dateTo, null, undefined, true) ?? `${lookup.dateFrom} to ${lookup.dateTo}`}, ${segmentPrompts(lookup.branded)}`}
                        </DialogDescription>
                    ) : null}
                </DialogHeader>
                <DialogBody>
                    {lookup ? (
                        <div className="flex flex-col gap-3" data-attr="content-autopilot-topic-brand-modal">
                            {topicBrandFailed && !detail ? (
                                <AiVisibilityBanner
                                    type="error"
                                    action={{
                                        children: 'Try again',
                                        onClick: loadTopicBrandPrompts,
                                        loading: topicBrandPromptsLoading,
                                    }}
                                >
                                    Couldn't load the prompts. Try again, and if it keeps happening contact support.
                                </AiVisibilityBanner>
                            ) : (
                                <>
                                    {detail ? <Chips detail={detail} brandName={brandName} /> : null}
                                    <AiVisibilityTable<AEOTopicBrandPromptApi>
                                        size="small"
                                        dataSource={detail?.prompts ?? []}
                                        loading={topicBrandPromptsLoading && !detail}
                                        loadingSkeletonRows={4}
                                        rowKey="prompt_id"
                                        columns={columns}
                                        emptyState="No answers to this topic's prompts in this window."
                                    />
                                </>
                            )}
                        </div>
                    ) : null}
                </DialogBody>
            </DialogContent>
        </Dialog>
    )
}
