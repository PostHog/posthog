import { LemonBanner } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import type { MemberSurveyResultsApi, ResultsRefusalEnumApi } from '../../generated/api.schemas'

const HIDDEN_REASON_COPY: Record<ResultsRefusalEnumApi, string> = {
    respond_first: 'Respond to see the results.',
    hidden_by_owner: 'The person who created this survey keeps the results private.',
    too_few_respondents:
        'Results appear after 3 people respond. With fewer responses, the totals could show who gave each answer.',
}

export interface SurveyMemberResultsProps {
    results: MemberSurveyResultsApi
}

export function SurveyMemberResults({ results }: SurveyMemberResultsProps): JSX.Element {
    if (results.hidden_reason) {
        return <LemonBanner type="info">{HIDDEN_REASON_COPY[results.hidden_reason]}</LemonBanner>
    }

    return (
        <div className="flex flex-col gap-4">
            {results.questions.map((question) => (
                <div key={question.question_id} className="flex flex-col gap-2">
                    <div className="font-semibold">{question.question_text}</div>
                    {question.question_type === 'open' ? (
                        <div className="text-secondary">
                            {question.response_count} written {question.response_count === 1 ? 'answer' : 'answers'}
                        </div>
                    ) : Object.keys(question.distribution).length === 0 ? (
                        <div className="text-secondary">No answers yet</div>
                    ) : (
                        Object.entries(question.distribution).map(([choice, count]) => (
                            <div key={choice} className="flex flex-col gap-1">
                                <div className="flex justify-between gap-2">
                                    <span className="truncate">{choice === '<other>' ? 'Other' : choice}</span>
                                    <span className="text-secondary shrink-0" translate="no">
                                        {count}
                                    </span>
                                </div>
                                <LemonProgress percent={(count / Math.max(question.response_count, 1)) * 100} />
                            </div>
                        ))
                    )}
                    {question.average !== null ? (
                        <div className="text-secondary">
                            Average <span translate="no">{question.average.toFixed(1)}</span>
                        </div>
                    ) : null}
                </div>
            ))}
        </div>
    )
}
