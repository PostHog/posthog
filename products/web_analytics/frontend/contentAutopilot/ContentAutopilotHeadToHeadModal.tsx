import { useActions, useValues } from 'kea'

import { Button, Dialog, DialogBody, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@posthog/quill'

import { dateFilterToText } from 'lib/utils/dateFilters'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { pluralize } from 'lib/utils/strings'

import type { AEOHeadToHeadPromptApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { AiVisibilityBanner } from './AiVisibilityBanner'
import { topicLabel } from './aiVisibilityFilters'
import { AiVisibilityLabelledChip } from './AiVisibilityLabelledChip'
import { AiVisibilityTable } from './AiVisibilityTable'
import { contentAutopilotHeadToHeadModalLogic } from './contentAutopilotHeadToHeadModalLogic'
import { ContentAutopilotLabelledRateBar } from './ContentAutopilotLabelledRateBar'
import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'
import { segmentPrompts } from './utils'

/** The prompts behind one topic of a competitor's head-to-head: who each prompt's shared answers name first. */
export const ContentAutopilotHeadToHeadModal = (): JSX.Element => {
    const { lookup, headToHeadPrompts, headToHeadPromptsLoading, headToHeadFailed } = useValues(
        contentAutopilotHeadToHeadModalLogic
    )
    const { closeHeadToHead, loadHeadToHeadPrompts, openHeadToHeadPrompt } = useActions(
        contentAutopilotHeadToHeadModalLogic
    )
    const prompts = headToHeadPrompts?.prompts ?? []
    const shared = prompts.reduce((sum, prompt) => sum + prompt.shared_answers, 0)
    const ownFirst = prompts.reduce((sum, prompt) => sum + prompt.own_first, 0)
    const name = lookup?.name ?? ''

    return (
        <Dialog open={!!lookup} onOpenChange={(next) => !next && closeHeadToHead()}>
            <DialogContent size="wide">
                <DialogHeader>
                    <DialogTitle>{lookup ? `You vs ${name} in ${topicLabel(lookup.topic)}` : ''}</DialogTitle>
                    {lookup ? (
                        <DialogDescription>
                            {`${dateFilterToText(lookup.dateFrom, lookup.dateTo, null, undefined, true) ?? `${lookup.dateFrom} to ${lookup.dateTo}`}, ${segmentPrompts(lookup.branded)}`}
                        </DialogDescription>
                    ) : null}
                </DialogHeader>
                <DialogBody>
                    {lookup ? (
                        <div className="flex flex-col gap-3" data-attr="content-autopilot-head-to-head-modal">
                            {headToHeadFailed && !headToHeadPrompts ? (
                                <AiVisibilityBanner
                                    type="error"
                                    action={{
                                        children: 'Try again',
                                        onClick: loadHeadToHeadPrompts,
                                        loading: headToHeadPromptsLoading,
                                    }}
                                >
                                    Couldn't load the prompts. Try again, and if it keeps happening contact support.
                                </AiVisibilityBanner>
                            ) : (
                                <>
                                    {headToHeadPrompts ? (
                                        <div className="flex flex-wrap items-center gap-1">
                                            <AiVisibilityLabelledChip label="Prompts">
                                                {humanFriendlyNumber(prompts.length)}
                                            </AiVisibilityLabelledChip>
                                            <AiVisibilityLabelledChip label="Shared answers">
                                                {humanFriendlyNumber(shared)}
                                            </AiVisibilityLabelledChip>
                                        </div>
                                    ) : null}
                                    {headToHeadPrompts && shared > 0 ? (
                                        <ContentAutopilotLabelledRateBar
                                            label="You first"
                                            rate={ownFirst / shared}
                                            tooltip={`${ownFirst} of ${pluralize(shared, 'shared answer')}`}
                                        />
                                    ) : null}
                                    <AiVisibilityTable<AEOHeadToHeadPromptApi>
                                        size="small"
                                        dataSource={prompts}
                                        loading={headToHeadPromptsLoading && !headToHeadPrompts}
                                        loadingSkeletonRows={4}
                                        rowKey="prompt_id"
                                        emptyState="No answers name both brands in this topic."
                                        columns={[
                                            {
                                                title: 'Prompt',
                                                key: 'prompt',
                                                className: 'w-full max-w-0',
                                                render: (_, prompt) => (
                                                    <Button
                                                        variant="link-foreground"
                                                        size="sm"
                                                        left
                                                        onClick={() => openHeadToHeadPrompt(prompt.prompt_id)}
                                                        // Not the cell's direct child, so quill's cell rule doesn't pull it into line.
                                                        className="-ms-2 max-w-full min-w-0 shrink"
                                                        title={prompt.prompt}
                                                        data-attr="content-autopilot-head-to-head-prompt"
                                                    >
                                                        <span className="truncate">{prompt.prompt}</span>
                                                    </Button>
                                                ),
                                            },
                                            {
                                                title: 'Shared answers',
                                                key: 'shared_answers',
                                                align: 'right',
                                                sorter: (a, b) => a.shared_answers - b.shared_answers,
                                                render: (_, prompt) => (
                                                    <span className="tabular-nums">
                                                        {humanFriendlyNumber(prompt.shared_answers)}
                                                    </span>
                                                ),
                                            },
                                            {
                                                title: 'You first',
                                                key: 'own_first_share',
                                                align: 'right',
                                                tooltip: `Share of the shared answers that name you before ${name}.`,
                                                sorter: (a, b) => a.own_first_share - b.own_first_share,
                                                render: (_, prompt) => (
                                                    <ContentAutopilotRateBar
                                                        rate={prompt.own_first_share}
                                                        tooltip={`You first in ${humanFriendlyNumber(prompt.own_first)} of ${pluralize(prompt.shared_answers, 'shared answer')}`}
                                                    />
                                                ),
                                            },
                                        ]}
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
