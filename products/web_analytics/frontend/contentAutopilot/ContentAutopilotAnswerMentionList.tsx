import { Button, Heading, Skeleton, Text } from '@posthog/quill'

import { pluralize } from 'lib/utils/strings'

import { AiVisibilityTag } from './AiVisibilityTag'
import type { AnswerMention, MentionSourceState } from './answerMentions'
import { ContentAutopilotRankedBrandList } from './ContentAutopilotRankedBrandList'

/** The brands one answer names, in the order it names them, with whether it also linked to each brand's site.
 *  Competitors come from the brand catalog and a long answer loads on its own, so the list waits for both and
 *  says when either couldn't load. */
export const ContentAutopilotAnswerMentionList = ({
    mentions,
    competitors,
    onRetryCompetitors,
    answer,
    onRetryAnswer,
}: {
    mentions: AnswerMention[]
    competitors: MentionSourceState
    onRetryCompetitors: () => void
    answer: MentionSourceState
    onRetryAnswer: () => void
}): JSX.Element => (
    <div className="flex flex-col gap-2" data-attr="content-autopilot-prompt-answer-mentions">
        <Heading size="sm" render={<h5 className="m-0" />}>
            Brands in this answer{competitors === 'ready' && answer === 'ready' ? ` (${mentions.length})` : ''}
        </Heading>
        {answer === 'failed' ? (
            <Text size="xs" variant="muted" className="m-0">
                Couldn't load the whole answer, so its brands aren't listed.{' '}
                <Button
                    variant="link-muted"
                    size="inline"
                    onClick={onRetryAnswer}
                    data-attr="content-autopilot-prompt-answer-text-retry"
                >
                    Try again
                </Button>
            </Text>
        ) : competitors === 'failed' ? (
            <Text size="xs" variant="muted" className="m-0">
                Couldn't load your competitors, so only your brand is marked.{' '}
                <Button
                    variant="link-muted"
                    size="inline"
                    onClick={onRetryCompetitors}
                    data-attr="content-autopilot-prompt-answer-competitors-retry"
                >
                    Try again
                </Button>
            </Text>
        ) : null}
        {answer === 'failed' ? null : competitors === 'loading' || answer === 'loading' ? (
            <div className="flex flex-col gap-1.5">
                <Skeleton className="h-4 w-40" />
                <Skeleton className="h-4 w-32" />
            </div>
        ) : mentions.length ? (
            <ContentAutopilotRankedBrandList
                items={mentions.map(({ brand, count, cited }) => ({
                    key: brand.key,
                    name: brand.name,
                    domain: brand.domain,
                    detail: (
                        <>
                            {pluralize(count, 'mention')}
                            {cited ? <AiVisibilityTag type="highlight">Cited</AiVisibilityTag> : null}
                        </>
                    ),
                }))}
            />
        ) : (
            <Text size="xs" variant="muted" className="m-0">
                This answer names neither your brand nor a confirmed competitor.
            </Text>
        )}
    </div>
)
