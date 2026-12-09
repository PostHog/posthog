import { useActions, useValues } from 'kea'

import { LemonTextArea } from '@posthog/lemon-ui'

import { LemonLabel } from 'lib/lemon-ui/LemonLabel'

import { errorTrackingTagRulesCreateBodyQuestionMax } from '../../../generated/api.zod'
import { tagRuleModalLogic } from './tagRuleModalLogic'

export function TagRuleQuestionField(): JSX.Element {
    const { rule, canUseDecisionModel } = useValues(tagRuleModalLogic)
    const { updateQuestion } = useActions(tagRuleModalLogic)

    return (
        <div>
            <LemonLabel htmlFor="tag-rule-question" className="mb-2">
                Yes/no question
            </LemonLabel>
            <LemonTextArea
                id="tag-rule-question"
                data-attr="error-tracking-tag-rule-question"
                aria-describedby="tag-rule-question-help"
                value={rule.question}
                maxLength={errorTrackingTagRulesCreateBodyQuestionMax}
                placeholder="Did this error happen because a network request failed or timed out?"
                disabled={!canUseDecisionModel}
                onChange={updateQuestion}
            />
            <div id="tag-rule-question-help" className="mt-2 flex flex-col gap-2 text-xs text-secondary">
                <p className="m-0">
                    Ask what caused the error, for example a failed network request or an overloaded database. The
                    decision model is rarely confident about how an error affects a person, so those questions tag few
                    issues.
                </p>
                <p className="m-0">
                    The decision model reads the error type and message, the stack trace, the error level, the page URL
                    without query parameters, the SDK, and whether the error was handled. It does not read custom
                    properties or the person. To tag by those, use a rule that matches properties.
                </p>
                <p className="m-0">
                    When the decision model is not confident that the answer is yes, the issue gets no tag.
                </p>
            </div>
        </div>
    )
}
